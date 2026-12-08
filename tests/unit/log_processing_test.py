# Copyright 2014 Scalyr Inc.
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
#
# author: Steven Czerwinski <czerwin@scalyr.com>
from __future__ import absolute_import
from __future__ import unicode_literals

__author__ = "czerwin@scalyr.com"

import atexit
import os
import shutil
import tempfile
import unittest
import sys
import time
import platform
from datetime import datetime, timezone, timedelta
from io import open

import mock
import pytest

import scalyr_agent.util as scalyr_util
from scalyr_agent.copying_manager.copying_manager import PathWorkerIdDict

from scalyr_agent.scalyr_client import EventSequencer
from scalyr_agent.line_matcher import LineMatcher
from scalyr_agent.log_processing import (
    LogFileIterator,
    LogLineSampler,
    LogLineRedacter,
    LogFileProcessor,
    LogMatcher,
    CRILogLineBuffer,
    CRIStreamBuffers,
)
from scalyr_agent.line_matcher import LineGrouper
from scalyr_agent.log_processing import FileSystem
from scalyr_agent.log_processing import CRILogLine, CRIParseError
from scalyr_agent.json_lib import JsonObject
from scalyr_agent.json_lib import JsonArray
from scalyr_agent.util import md5_hexdigest
from scalyr_agent.configuration import Configuration, BadConfiguration
from scalyr_agent.platform_controller import DefaultPaths

from scalyr_agent.test_base import ScalyrTestCase
from scalyr_agent.test_base import skipIf

import six
from six import unichr


class Timestamp:
    def __init__(self, iso, nanos):
        self.iso = iso
        self.nanos = nanos


def timestamp_generator(seconds_ago_start):
    now = datetime.now(timezone.utc).astimezone()
    start_timestamp = now - timedelta(minutes=seconds_ago_start)

    for seconds_after in range(0, 1000):
        timestamp = start_timestamp + timedelta(seconds=seconds_after)
        yield Timestamp(
            bytes(timestamp.isoformat(), "utf-8"),
            round(timestamp.timestamp() * 1000 * 1000) * 1000,
        )


def assert_line(log_line, line, timestamp, stream):
    assert log_line.line == line
    assert log_line.timestamp == timestamp
    assert log_line.attrs["stream"] == stream


class TestCRILogLineBuffer(ScalyrTestCase):
    def test_is_partial_on_empty(self):
        assert CRILogLineBuffer(first_line_time=0).is_partial

    def test_is_partial(self):
        LINE_1 = "line 1"
        LINE_2 = "line 2"

        buffer = CRILogLineBuffer(first_line_time=0)
        buffer.append(CRILogLine(0, "stdout", ["P"], LINE_1, None))

        assert buffer.is_partial

        buffer.append(CRILogLine(0, "stdout", ["F"], LINE_2, None))

        assert not buffer.is_partial


class TestCRIStreamBuffers(ScalyrTestCase):
    def test_completed_on_empty(self):
        assert None is CRIStreamBuffers(
            max_line_size=10, line_completion_wait_time=10
        ).pop_completed(current_time=1)

    def test_completed(self):
        buffers = CRIStreamBuffers(max_line_size=100, line_completion_wait_time=10)
        assert None is buffers.append_log_line(
            CRILogLine(0, "stdout", ["P"], "line 01 ", None), 0
        )
        assert (
            buffers.append_log_line(CRILogLine(1, "stderr", ["F"], "line 02 ", None), 1)
            .build_cri_result(True)
            .line
            == b"line 02 \n"
        )

        assert None is buffers.pop_completed(current_time=1)

        assert None is buffers.append_log_line(
            CRILogLine(2, "stderr", ["P"], "line 03 ", None), 2
        )
        assert None is buffers.append_log_line(
            CRILogLine(3, "stdout", ["P"], "line 04 ", None), 3
        )
        assert (
            buffers.append_log_line(CRILogLine(4, "stderr", ["F"], "line 05 ", None), 4)
            .build_cri_result(True)
            .line
            == b"line 03 line 05 \n"
        )

        assert None is buffers.pop_completed(current_time=5)

        assert None is buffers.pop_completed(current_time=10)
        assert (
            buffers.pop_completed(current_time=11).build_cri_result(True).line
            == b"line 01 line 04 \n"
        )

    def test_completed_max_length(self):
        LINE_LEN = len("line 00 ")

        buffers = CRIStreamBuffers(
            max_line_size=LINE_LEN * 2, line_completion_wait_time=10
        )
        buffers.append_log_line(CRILogLine(0, "stdout", ["P"], "line 00 ", None), 0)
        buffers.append_log_line(CRILogLine(1, "stderr", ["P"], "line 01 ", None), 1)

        assert None is buffers.pop_completed(current_time=2)

        assert (
            buffers.append_log_line(CRILogLine(2, "stdout", ["P"], "line 02 ", None), 2)
            .build_cri_result(True)
            .line
            == b"line 00 line 02 \n"
        )


class TestCRILogParsing(ScalyrTestCase):
    def test_invalid_line(self):
        line = b"sdflkjasdlfkjweirjlasdfj"
        with pytest.raises(CRIParseError):
            CRILogLine.from_raw_line(line)

    def test_invalid_timestamp(self):
        line = b"sdflkjasdlfk jweirjlasdfj"
        with pytest.raises(CRIParseError):
            CRILogLine.from_raw_line(line)

    def test_missing_stream(self):
        line = b"2019-04-08T15:18:20.56064743Z "
        with pytest.raises(CRIParseError):
            CRILogLine.from_raw_line(line)

    def test_invalid_stream(self):
        line = b"2019-04-08T15:18:20.56064743Z foobar"
        with pytest.raises(CRIParseError):
            CRILogLine.from_raw_line(line)

    def test_missing_tags(self):
        line = b"2019-04-08T15:18:20.56064743Z stdout "
        with pytest.raises(CRIParseError):
            CRILogLine.from_raw_line(line)

    def test_multi_tags(self):
        line = b"2019-04-08T15:18:20.56064743Z stdout P:B:F message"
        cri_log_line = CRILogLine.from_raw_line(line)
        self.assertEqual(1554736700560647430, cri_log_line.timestamp)
        self.assertEqual("stdout", cri_log_line.stream)
        self.assertEqual(["P", "B", "F"], cri_log_line.tags)
        self.assertEqual("message", cri_log_line.message)

    def test_tags_full_and_partial_missing(self):
        line = b"2019-04-08T15:18:20.56064743Z stdout A:B:D message"
        with pytest.raises(CRIParseError):
            CRILogLine.from_raw_line(line)

    def test_missing_log(self):
        line = b"2019-04-08T15:18:20.56064743Z stdout P "
        cri_log_line = CRILogLine.from_raw_line(line)
        self.assertEqual(1554736700560647430, cri_log_line.timestamp)
        self.assertEqual("stdout", cri_log_line.stream)
        self.assertEqual(["P"], cri_log_line.tags)
        self.assertEqual("", cri_log_line.message)

    def test_valid_line_stdout(self):
        line = b"2019-04-08T15:18:20.56064743Z stdout P message"
        cri_log_line = CRILogLine.from_raw_line(line)
        self.assertEqual(1554736700560647430, cri_log_line.timestamp)
        self.assertEqual("stdout", cri_log_line.stream)
        self.assertEqual(["P"], cri_log_line.tags)
        self.assertEqual("message", cri_log_line.message)

    def test_valid_line_stderr(self):
        line = b"2019-04-08T15:18:20.56064743Z stderr P message"
        cri_log_line = CRILogLine.from_raw_line(line)
        self.assertEqual(1554736700560647430, cri_log_line.timestamp)
        self.assertEqual("stderr", cri_log_line.stream)
        self.assertEqual(["P"], cri_log_line.tags)
        self.assertEqual("message", cri_log_line.message)

    def test_valid_line_single(self):
        line = b"2019-04-08T15:18:20.56064743Z stdout F message"
        cri_log_line = CRILogLine.from_raw_line(line)
        self.assertEqual(1554736700560647430, cri_log_line.timestamp)
        self.assertEqual("stdout", cri_log_line.stream)
        self.assertEqual(["F"], cri_log_line.tags)
        self.assertEqual("message", cri_log_line.message)

    def test_valid_line_partial(self):
        line = b"2019-04-08T15:18:20.56064743Z stdout P message"
        cri_log_line = CRILogLine.from_raw_line(line)
        self.assertEqual(1554736700560647430, cri_log_line.timestamp)
        self.assertEqual("stdout", cri_log_line.stream)
        self.assertEqual(["P"], cri_log_line.tags)
        self.assertEqual("message", cri_log_line.message)


class TestLogFileIterator(ScalyrTestCase):
    def setUp(self):
        super(TestLogFileIterator, self).setUp()
        self.__tempdir = tempfile.mkdtemp()
        self.__file_system = FileSystem()
        self.__path = os.path.join(self.__tempdir, "text.txt")
        self.__fake_time = 10

        self.write_file(self.__path, b"")

        self.log_file = self._create_iterator({"path": self.__path})
        self.log_file.set_parameters(max_line_length=5, page_size=20)
        self.scan_for_new_bytes()

    def _create_iterator(self, log_config, checkpoint=None, config=None):
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        if config is None:
            config = DEFAULT_CONFIG

        return LogFileIterator(
            log_config.get("path", self.__path),
            config,
            log_config,
            file_system=self.__file_system,
            checkpoint=checkpoint,
        )

    def tearDown(self):
        self.log_file.close()
        shutil.rmtree(self.__tempdir)

    def readline(self, time_advance=10):
        self.__fake_time += time_advance

        return self.log_file.readline(current_time=self.__fake_time)

    def mark(self, position, time_advance=10):
        self.__fake_time += time_advance
        self.log_file.mark(position, current_time=self.__fake_time)

    def scan_for_new_bytes(self, time_advance=10):
        self.__fake_time += time_advance
        self.log_file.scan_for_new_bytes(current_time=self.__fake_time)

    def test_initial_scan(self):
        self.append_file(self.__path, b"L1\n", b"L2\n")
        self.log_file.scan_for_new_bytes()

        result = self.readline()

        self.assertEqual(result.line, b"L1\n")

    def test_continue_through_matcher(self):

        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(DEFAULT_CONTINUE_THROUGH),
        }
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        matcher = LineMatcher.create_line_matchers(log_config, 100, 60)
        self.log_file.set_line_matcher(matcher)
        self.log_file.set_parameters(100, 100)

        expected = b"--multi\n--continue\n--some more\n"
        expected_next = b"the end\n"
        self.append_file(self.__path, expected, expected_next)
        self.log_file.scan_for_new_bytes()

        self.assertEqual(expected, self.readline().line)
        self.assertEqual(expected_next, self.readline().line)

    def test_continue_past_matcher(self):
        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(DEFAULT_CONTINUE_PAST),
        }
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        matcher = LineMatcher.create_line_matchers(log_config, 100, 60)
        self.log_file.set_line_matcher(matcher)
        self.log_file.set_parameters(100, 100)

        expected = b"--multi\\\n--continue\\\n--some more\n"
        expected_next = b"the end\n"
        self.append_file(self.__path, expected, expected_next)
        self.log_file.scan_for_new_bytes()

        self.assertEqual(expected, self.readline().line)
        self.assertEqual(expected_next, self.readline().line)

    def test_halt_before_matcher(self):
        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(DEFAULT_HALT_BEFORE),
        }
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        matcher = LineMatcher.create_line_matchers(log_config, 100, 60)
        self.log_file.set_line_matcher(matcher)
        self.log_file.set_parameters(100, 100)

        expected = b"--begin\n--continue\n"
        expected_next = b"the end\n"
        self.append_file(self.__path, expected, b"--end\n", expected_next)
        self.log_file.scan_for_new_bytes()

        self.assertEqual(expected, self.readline().line)
        self.assertEqual(b"--end\n", self.readline().line)
        self.assertEqual(expected_next, self.readline().line)

    def test_halt_with_matcher(self):
        log_config = {"path": self.__path, "lineGroupers": JsonArray(DEFAULT_HALT_WITH)}
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        matcher = LineMatcher.create_line_matchers(log_config, 100, 60)
        self.log_file.set_line_matcher(matcher)
        self.log_file.set_parameters(100, 100)

        expected = b"--start\n--continue\n--stop\n"
        expected_next = b"the end\n"
        self.append_file(self.__path, expected, expected_next)
        self.log_file.scan_for_new_bytes()

        self.assertEqual(expected, self.readline().line)
        self.assertEqual(expected_next, self.readline().line)

    def test_cri_partial_lines(self):
        timestamp_gen = timestamp_generator(10)
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.scan_for_new_bytes()

        lines = [
            next(timestamp_gen).iso + b" stdout F full_content_1\n",
            next(timestamp_gen).iso + b" stdout P partial_content_1\n",
            next(timestamp_gen).iso + b" stdout F -full_content_2\n",
            next(timestamp_gen).iso + b" stdout F full_content_3\n",
        ]
        self.append_file(self.__path, *lines)

        self.scan_for_new_bytes()

        assert self.readline().line == b"full_content_1\n"
        assert self.readline().line == b"partial_content_1-full_content_2\n"
        assert self.readline().line == b"full_content_3\n"

    def test_cri_empty_lines(self):
        timestamp_gen = timestamp_generator(10)
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.scan_for_new_bytes()

        lines = [
            next(timestamp_gen).iso + b" stdout F full_content_1\n",
            next(timestamp_gen).iso + b" stdout P \n",
            next(timestamp_gen).iso + b" stdout F full_content_2\n",
            next(timestamp_gen).iso + b" stdout F \n",
        ]
        self.append_file(self.__path, *lines)

        self.scan_for_new_bytes()

        assert self.readline().line == b"full_content_1\n"
        assert self.readline().line == b"full_content_2\n"
        assert self.readline().line == b"\n"

    def test_cri_windows_eol(self):
        timestamp_gen = timestamp_generator(10)
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.scan_for_new_bytes()

        lines = [
            next(timestamp_gen).iso + b" stdout F full_content_1\r\n",
            next(timestamp_gen).iso + b" stdout P partial_content_1\r\n",
            next(timestamp_gen).iso + b" stdout F full_content_2\r\n",
            next(timestamp_gen).iso + b" stdout F full_content_3\r\n",
        ]
        self.append_file(self.__path, *lines)

        self.scan_for_new_bytes()

        assert self.readline().line == b"full_content_1\n"
        assert self.readline().line == b"partial_content_1full_content_2\n"
        assert self.readline().line == b"full_content_3\n"

    def test_cri_split_messages_mixed_streams(self):
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.scan_for_new_bytes()

        lines = [
            b"2023-12-20T16:18:41.129027195+00:00 stdout F stdout: line 1\n",
            b"2023-12-20T16:18:41.129027195+00:00 stdout P BEGIN PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:41.129069776+00:00 stderr F stderr: line 1\n",
            b"2023-12-20T16:18:41.129069776+00:00 stderr P BEGIN PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:42.129069776+00:00 stderr P -MIDDLE OF PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:43.186370550+00:00 stdout F -END PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:43.187212946+00:00 stderr F -END PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:43.194095421+00:00 stdout F stdout: line 2\n",
        ]

        self.append_file(self.__path, *lines)

        self.scan_for_new_bytes()

        assert_line(self.readline(), b"stdout: line 1\n", 1703089121129027195, "stdout")
        assert_line(self.readline(), b"stderr: line 1\n", 1703089121129069776, "stderr")
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL_MESSAGE-END PARTIAL_MESSAGE\n",
            1703089121129027195,
            "stdout",
        )
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL_MESSAGE-MIDDLE OF PARTIAL_MESSAGE-END PARTIAL_MESSAGE\n",
            1703089121129069776,
            "stderr",
        )
        assert_line(self.readline(), b"stdout: line 2\n", 1703089123194095421, "stdout")

    def test_cri_split_messages_mixed_streams_small_page_size(self):
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.scan_for_new_bytes()

        lines = [
            b"2023-12-20T16:18:41.129027195+00:00 stdout F stdout: line 1\n",
            b"2023-12-20T16:18:41.129027195+00:00 stdout P BEGIN PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:41.129027195+00:00 stdout P -MIDDLE OF PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:41.129069776+00:00 stderr F stderr: line 1\n",
            b"2023-12-20T16:18:41.129069776+00:00 stderr P BEGIN PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:42.129069776+00:00 stderr P -MIDDLE OF PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:43.186370550+00:00 stdout F -END PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:43.187212946+00:00 stderr F -END PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:43.194095421+00:00 stdout F stdout: line 2\n",
        ]

        self.append_file(self.__path, *lines)

        self.scan_for_new_bytes()

        assert_line(self.readline(), b"stdout: line 1\n", 1703089121129027195, "stdout")
        assert_line(self.readline(), b"stderr: line 1\n", 1703089121129069776, "stderr")
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL_MESSAGE-MIDDLE OF PARTIAL_MESSAGE-END PARTIAL_MESSAGE\n",
            1703089121129027195,
            "stdout",
        )
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL_MESSAGE-MIDDLE OF PARTIAL_MESSAGE-END PARTIAL_MESSAGE\n",
            1703089121129069776,
            "stderr",
        )
        assert_line(self.readline(), b"stdout: line 2\n", 1703089123194095421, "stdout")

    def test_line_completion_wait_time(self):
        self.log_file = self._create_iterator(
            log_config={"path": self.__path, "parse_format": "cri"},
            config=_create_configuration({"line_completion_wait_time": 0.5}),
        )
        self.scan_for_new_bytes()

        lines = [
            b"2024-01-02T12:27:16.290902843+00:00 " + body
            for body in [
                b"stdout P BEGIN PARTIAL MESSAGE\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stdout P -MIDDLE PARTIAL MESSAGE\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stdout F END PARTIAL MESSAGE\n",
            ]
        ]

        self.append_file(self.__path, *lines)

        self.scan_for_new_bytes()

        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL MESSAGE-MIDDLE PARTIAL MESSAGE\n",
            1704198436290902843,
            "stdout",
        )
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(
            self.readline(), b"END PARTIAL MESSAGE\n", 1704198436290902843, "stdout"
        )

    def test_cri_skip_un_parseable_lines(self):
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.scan_for_new_bytes()

        timestamp_gen = timestamp_generator(10)

        lines = [
            (next(timestamp_gen), body)
            for body in [
                b"stdout F stdout: line 1\n",
                b"stderr F stderr: line 1\n",
                b"BAD_FORMAT\n",
                b"stdout F stdout: line 2\n",
                b"stderr F stderr: line 2\n",
                b"stderr P BEGIN PARTIAL_MESSAGE\n",
                b"stdout P BEGIN PARTIAL_MESSAGE\n",
                b"BAD_FORMAT\n",
                b"stdout F -END PARTIAL_MESSAGE\n",
                b"stderr F -END PARTIAL_MESSAGE\n",
            ]
        ]

        self.append_file(
            self.__path, *map(lambda line: line[0].iso + b" " + line[1], lines)
        )

        self.scan_for_new_bytes()

        assert_line(self.readline(), b"stdout: line 1\n", lines[0][0].nanos, "stdout")
        assert_line(self.readline(), b"stderr: line 1\n", lines[1][0].nanos, "stderr")
        assert_line(self.readline(), b"stdout: line 2\n", lines[3][0].nanos, "stdout")
        assert_line(self.readline(), b"stderr: line 2\n", lines[4][0].nanos, "stderr")
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL_MESSAGE-END PARTIAL_MESSAGE\n",
            lines[6][0].nanos,
            "stdout",
        )
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL_MESSAGE-END PARTIAL_MESSAGE\n",
            lines[5][0].nanos,
            "stderr",
        )

    def test_multiple_line_groupers(self):
        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(
                DEFAULT_CONTINUE_THROUGH,
                DEFAULT_CONTINUE_PAST,
                DEFAULT_HALT_BEFORE,
                DEFAULT_HALT_WITH,
            ),
        }
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        matcher = LineMatcher.create_line_matchers(log_config, 100, 60)
        self.log_file.set_line_matcher(matcher)
        self.log_file.set_parameters(200, 200)
        expected = [
            b"--multi\n--continue\n--some more\n",
            b"single line\n",
            b"multi\\\n--continue\\\n--some more\n",
            b"single line\n",
            b"--begin\n--continue\n",
            b"--end\n",
            b"--start\n--continue\n--stop\n",
            b"the end\n",
        ]

        self.append_file(self.__path, b"".join(expected))
        self.log_file.scan_for_new_bytes()

        for line in expected:
            self.assertEqual(line, self.readline().line)

    def test_line_groupers_non_utf8_data_errors_strict(self):
        # If errors="strict", code should fail
        LineGrouper.DECODE_ERRORS_VALUE = "strict"

        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(
                DEFAULT_CONTINUE_THROUGH,
                DEFAULT_CONTINUE_PAST,
                DEFAULT_HALT_BEFORE,
                DEFAULT_HALT_WITH,
            ),
        }

        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        matcher = LineMatcher.create_line_matchers(log_config, 100, 60)
        self.log_file.set_line_matcher(matcher)
        self.log_file.set_parameters(200, 200)

        line_data = [
            b"--multi\n--continue\n--\xBA\xDD\\xAT\xA0some more\n",
            b"single line\n",
            b"multi\\\n--\xBA\xDD\\xAT\xA0continue\\\n--some more\n",
            b"single line\n",
            b"--begin\n--continue\xBA\xDD\\xAT\xA0\n",
            b"--end\n",
            b"--start\n--continue\n--stop\n",
            b"the end\n",
        ]

        self.append_file(self.__path, b"".join(line_data))
        self.log_file.scan_for_new_bytes()

        expected_msg = "invalid start byte"
        self.assertRaisesRegex(
            UnicodeDecodeError, expected_msg, lambda: self.readline().line
        )

        result = self.readline().line
        self.assertEqual(result, line_data[1])

        expected_msg = "invalid start byte"
        self.assertRaisesRegex(
            UnicodeDecodeError, expected_msg, lambda: self.readline().line
        )

    def test_line_groupers_non_utf8_data_errors_replace(self):
        # errors="replace"
        LineGrouper.DECODE_ERRORS_VALUE = "replace"

        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(
                DEFAULT_CONTINUE_THROUGH,
                DEFAULT_CONTINUE_PAST,
                DEFAULT_HALT_BEFORE,
                DEFAULT_HALT_WITH,
            ),
        }

        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        matcher = LineMatcher.create_line_matchers(log_config, 100, 60)
        self.log_file.set_line_matcher(matcher)
        self.log_file.set_parameters(200, 200)

        # Lines contains corrupted / bad utf8 sequence
        # UnicodeDecodeError: 'utf-8' codec can't decode byte 0xba in position 2: invalid start byte
        line_data = [
            b"--multi\n--continue\n--\xBA\xDD\\xAT\xA0some more\n",
            b"single line\n",
            b"multi\\\n--\xBA\xDD\\xAT\xA0continue\\\n--some more\n",
            b"single line\n",
            b"--begin\n--continue\xBA\xDD\\xAT\xA0\n",
            b"--end\n",
            b"--start\n--continue\n--stop\n",
            b"the end\n",
        ]
        expected = [
            b"--multi\n--continue\n--\xba\xdd\\xAT\xa0some more\n",
            b"single line\n",
            b"multi\\\n--\xBA\xDD\\xAT\xA0continue\\\n--some more\n",
            b"single line\n",
            b"--begin\n--continue\xba\xdd\\xAT\xa0\n",
            b"--end\n",
            b"--start\n--continue\n--stop\n",
            b"the end\n",
        ]

        self.append_file(self.__path, b"".join(line_data))
        self.log_file.scan_for_new_bytes()

        for line in expected:
            actual_line = self.readline().line
            self.assertEqual(line, actual_line)

    def test_multiple_line_grouper_options(self):
        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(
                JsonObject(
                    {
                        "start": "^--multi",
                        "continueThrough": "^--",
                        "continuePast": "\n",
                    }
                )
            ),
        }
        self.assertRaises(BadConfiguration, DEFAULT_CONFIG.parse_log_config, log_config)

    def test_insufficient_line_grouper_options(self):
        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(JsonObject({"start": "^--multi"})),
        }
        self.assertRaises(BadConfiguration, DEFAULT_CONFIG.parse_log_config, log_config)

    def test_multiple_scans(self):
        self.append_file(
            self.__path,
            b"L001\n",
            b"L002\n",
            b"L003\n",
            b"L004\n",
            b"L005\n",
            b"L006\n",
        )
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.log_file.page_reads, 1)
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"L003\n")
        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.readline().line, b"L005\n")
        self.assertEqual(self.readline().line, b"L006\n")
        self.assertEqual(self.log_file.page_reads, 2)

    def test_no_more_content(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"")

    def test_more_bytes_added(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"")

        self.append_file(self.__path, b"L03\n", b"L04\n")
        _, first_sequence_number = self.log_file.get_sequence()

        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L03\n")
        self.assertEqual(self.readline().line, b"L04\n")
        self.assertEqual(self.readline().line, b"")

        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number > first_sequence_number)

    # Since it cannot keep file handles open when they are deleted, win32 cannot handle this case
    @skipIf(platform.system() == "Windows", "Skipping tests under Windows")
    def test_deleted_file(self):
        _, first_sequence_number = self.log_file.get_sequence()

        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.delete_file(self.__path)

        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"")
        self.assertFalse(self.log_file.at_end)

        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number > first_sequence_number)

        self.scan_for_new_bytes(time_advance=60 * 11)
        self.assertTrue(self.log_file.at_end)

    # Since it cannot keep file handles open when their permissions are changed, win32 cannot handle this case:
    @skipIf(platform.system() == "Windows", "Skipping tests under Windows")
    def test_losing_read_access(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        restore_access = self.remove_read_access()
        os.chmod(self.__tempdir, 0)
        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"")
        self.assertFalse(self.log_file.at_end)

        self.scan_for_new_bytes(time_advance=60 * 11)
        self.assertTrue(self.log_file.at_end)
        restore_access()

    def test_find_copy_truncate_file_number_ext(self):
        # Test find_copy_truncate_file with .1 name rotation scheme
        filename = os.path.basename(self.__path)
        copied_file = os.path.join(self.__tempdir, filename + ".1")
        self.write_file(copied_file, b"")
        located_copy_truncate_file = (
            self.log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file, located_copy_truncate_file)

    def test_find_copy_truncate_file_selection(self):
        # Verify if only appropriate candidate for the copy file is selected..
        filename, ext = os.path.splitext(os.path.basename(self.__path))

        similar_file_path = os.path.join(
            self.__tempdir, filename + "_and_something.txt"
        )
        similar_file_path_date = os.path.join(
            self.__tempdir, filename + "_and_something-20210101"
        )
        similar_file_path_ext = os.path.join(
            self.__tempdir, filename + "_and_something.txt.1"
        )

        copied_file = os.path.join(self.__tempdir, self.__path + ".1")
        self.write_file(copied_file, b"")

        self.write_file(similar_file_path, b"")
        self.write_file(similar_file_path_date, b"")
        self.write_file(similar_file_path_ext, b"")
        located_copy_truncate_file = (
            self.log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file, located_copy_truncate_file)

    def test_find_copy_truncate_file_date_ext(self):
        # Test find_copy_truncate_file with .1 name rotation scheme
        filename = os.path.basename(self.__path)
        copied_file = os.path.join(self.__tempdir, filename + "-20210101")
        self.write_file(copied_file, b"")
        located_copy_truncate_file = (
            self.log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file, located_copy_truncate_file)

    def test_find_copy_truncate_with_ext_option_filename(self):
        # Test find_copy_truncate_file with date rotation scheme
        filename = os.path.join(self.__tempdir, "app.log")
        self.write_file(filename, b"")
        copied_file = os.path.join(self.__tempdir, "app.1.log")
        self.write_file(copied_file, b"")
        app_log_file = self._create_iterator({"path": filename})
        located_copy_truncate_file = (
            app_log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file, located_copy_truncate_file)

    def test_find_copy_truncate_with_ext_dateext_option_filename(self):
        # Test find_copy_truncate_file with date and extension rotation scheme
        filename = os.path.join(self.__tempdir, "app.log")
        self.write_file(filename, b"")
        copied_file = os.path.join(self.__tempdir, "app-20210101.log")
        self.write_file(copied_file, b"")
        app_log_file = self._create_iterator({"path": filename})
        located_copy_truncate_file = (
            app_log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file, located_copy_truncate_file)

    def test_find_copy_truncate_with_ext_and_dateext_option_filename(self):
        # Test find_copy_truncate_file with date rotation scheme
        filename = os.path.join(self.__tempdir, "app.log")
        self.write_file(filename, b"")
        copied_file = os.path.join(self.__tempdir, "app.1.log")
        self.write_file(copied_file, b"")
        app_log_file = self._create_iterator({"path": filename})
        located_copy_truncate_file = (
            app_log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file, located_copy_truncate_file)

    def test_find_copy_truncate_multiple_files(self):
        # Test find_copy_truncate_file with multiple files - most recent file is used
        filename = os.path.basename(self.__path)
        copied_file_2 = os.path.join(self.__tempdir, filename + ".2")
        copied_file_1 = os.path.join(self.__tempdir, filename + ".1")

        self.write_file(copied_file_2, b"")
        # No easy way to modify file ctime from Python, sleep to have later ctime
        time.sleep(0.01)
        self.write_file(copied_file_1, b"")

        located_copy_truncate_file = (
            self.log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file_1, located_copy_truncate_file)

    def test_find_copy_truncate_compressed_files(self):
        # Test find_copy_truncate_file ignores compressed log files
        filename = os.path.basename(self.__path)
        copied_file_2 = os.path.join(self.__tempdir, filename + ".2.gz")
        copied_file_1 = os.path.join(self.__tempdir, filename + ".1.gz")

        self.write_file(copied_file_2, b"")
        # No easy way to modify file ctime from Python, sleep to have later ctime
        time.sleep(0.01)
        self.write_file(copied_file_1, b"")

        located_copy_truncate_file = (
            self.log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(None, located_copy_truncate_file)

    @skipIf(
        platform.system() == "Windows", "Skipping Linux copy truncate tests on Windows"
    )
    def test_rotated_file_with_copy_truncate(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(b"L001\n", self.readline().line)
        self.assertEqual(b"L002\n", self.readline().line)
        self.assertEqual(b"", self.readline().line)

        _, first_sequence_number = self.log_file.get_sequence()

        # Write additional bytes to file that are not read before copy occurs
        self.append_file(self.__path, b"L003\n")

        # Copy log file
        filename = os.path.basename(self.__path)
        copied_file = os.path.join(self.__tempdir, filename + ".1")
        shutil.copy(self.__path, copied_file)

        # Truncate log file and write new bytes to it
        self.truncate_file(self.__path)
        self.append_file(self.__path, b"L004\n")
        self.scan_for_new_bytes()

        # Verify lines from copied and truncated log file are read
        self.assertEqual(b"L003\n", self.readline().line)
        self.assertEqual(b"L004\n", self.readline().line)
        self.assertEqual(b"", self.readline().line)

        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number > first_sequence_number)

    # Since it cannot keep file handles open when they are deleted/moved, win32 cannot handle this case:
    @skipIf(platform.system() == "Windows", "Skipping tests under Windows")
    def test_rotating_log_file_with_move(self):
        self.append_file(self.__path, b"L001\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"")

        _, first_sequence_number = self.log_file.get_sequence()

        self.append_file(self.__path, b"L002\n", b"L003\n")
        self.move_file(self.__path, self.__path + ".1")
        self.write_file(self.__path, b"L004\n", b"L005\n")
        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L002\n")

        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number > first_sequence_number)

        _, first_sequence_number = self.log_file.get_sequence()
        self.assertEqual(self.readline().line, b"L003\n")
        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number > first_sequence_number)

        _, first_sequence_number = self.log_file.get_sequence()
        self.assertEqual(self.readline().line, b"L004\n")
        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number > first_sequence_number)

        self.assertEqual(self.readline().line, b"L005\n")
        self.assertEqual(self.readline().line, b"")

        self.mark(self.log_file.tell())
        self.assertEqual(self.log_file.get_open_files_count(), 1)

    def test_rotated_file_with_truncation_and_deletion(self):
        # This tests an old bug that caused us problems in production.  Basically, it tests
        # what happens if you truncate a file while you were in the middle of reading it, with
        # new content after it.
        self.append_file(
            self.__path,
            b"L001\n",
            b"L002\n",
            b"L003\n",
            b"L004\n",
            b"L005\n",
            b"L006\n",
            b"L007\n",
            b"L008\n",
        )
        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")

        self.truncate_file(self.__path)
        self.delete_file(self.__path)
        self.write_file(self.__path, b"L009\n", b"L010\n", b"L011\n", b"L012\n")
        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L003\n")
        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.readline().line, b"L009\n")
        self.assertEqual(self.readline().line, b"L010\n")
        self.assertEqual(self.readline().line, b"L011\n")
        self.assertEqual(self.readline().line, b"L012\n")
        self.assertEqual(self.readline().line, b"")

    def test_holes_in_file(self):
        # Since it cannot keep file handles open when they are moved/deleted, win32 cannot handle this case:
        if sys.platform == "win32":
            return

        # This is a more general case of the rotated_file_with_truncation_and_deletion.
        # It essentially creates holes in the virtual file that the __fill_buffer code most correctly
        # deal with.
        # We do this by rotating the log file 3 times.
        # The names of where we rotate the log file to.
        first_portion = os.path.join(self.__tempdir, "first.txt")
        second_portion = os.path.join(self.__tempdir, "second.txt")
        third_portion = os.path.join(self.__tempdir, "third.txt")

        # First rotate.  We need the scan_for_new_bytes to make sure the LogFileIterator notices this file and
        # remembers its file handle.
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.scan_for_new_bytes()
        self.move_file(self.__path, first_portion)

        self.write_file(self.__path, b"L003\n", b"L004\n")
        self.scan_for_new_bytes()
        self.move_file(self.__path, second_portion)

        self.write_file(self.__path, b"L005\n", b"L006\n")
        self.scan_for_new_bytes()
        self.move_file(self.__path, third_portion)

        self.write_file(self.__path, b"L007\n")

        self.scan_for_new_bytes()
        original_position = self.log_file.tell()

        # Read through massively rotated file and verify all of the parts are there.
        self.assertEqual(self.readline().line, b"L001\n")

        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"L003\n")
        _, first_sequence_number = self.log_file.get_sequence()

        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.readline().line, b"L005\n")
        hole_position = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L006\n")
        self.assertEqual(self.readline().line, b"L007\n")
        self.assertEqual(self.readline().line, b"")

        # Now we go back to the begin and read it over again, but this time, remove a few of the portions
        # by truncating them.  In particular, we remove the first_portion to test what happens when we seek to
        # an invalid byte offset.  Also, remove_third_portion to test that we correctly jump offset even after
        # a good chunk of data.
        self.truncate_file(first_portion)
        self.truncate_file(third_portion)

        self.log_file.seek(original_position)

        self.assertEqual(self.readline().line, b"L003\n")
        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number == first_sequence_number)

        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.readline().line, b"L007\n")
        self.assertEqual(self.readline().line, b"")

        # We should also have the same number of bytes that should have been returned for the entire file.
        self.assertEqual(
            self.log_file.bytes_between_positions(
                original_position, self.log_file.tell()
            ),
            35,
        )

        # The buffer should hold L003 to L007.  We next test that if we try to seek to a position that should
        # already be in the buffer but isn't because it is a hole, we get the next line.  Also verify that we
        # did really test this case by making sure no new pages were read into cache.
        page_reads = self.log_file.page_reads

        self.log_file.seek(hole_position)
        self.assertEqual(self.readline().line, b"L007\n")
        self.assertEqual(self.readline().line, b"")

        self.assertEqual(self.log_file.page_reads, page_reads)

    def test_partial_line(self):
        self.append_file(self.__path, b"L001")
        self.assertEqual(self.readline(time_advance=1).line, b"")

        self.scan_for_new_bytes(time_advance=1)
        self.assertEqual(self.readline(time_advance=1).line, b"")

        self.scan_for_new_bytes(time_advance=4)
        self.assertEqual(self.readline().line, b"L001")

    def test_set_position_with_valid_mark(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()

        position = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        _, first_sequence_number = self.log_file.get_sequence()

        self.log_file.seek(position)
        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number == first_sequence_number)

    def test_reuse_position_object_with_tell(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()

        position = self.log_file.tell()
        original = position
        self.assertEqual(self.readline().line, b"L001\n")
        position = self.log_file.tell(dest=position)
        self.assertIs(original, position)
        self.assertEqual(self.readline().line, b"L002\n")

        self.log_file.seek(position)
        self.assertEqual(self.readline().line, b"L002\n")

    def test_mark_does_not_move_position(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        position = self.log_file.tell()
        self.mark(self.log_file.tell())

        self.assertEqual(self.readline().line, b"L003\n")

        self.log_file.seek(position)
        self.assertEqual(self.readline().line, b"L003\n")

    def test_set_invalid_position_after_mark(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()
        position = self.log_file.tell()

        self.assertEqual(self.readline().line, b"L001\n")

        self.mark(self.log_file.tell())

        self.assertEqual(self.readline().line, b"L002\n")

        self.assertRaises(Exception, self.log_file.seek, position)

    def test_checkpoint(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n", b"L004\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.mark(self.log_file.tell())
        self.assertEqual(self.readline().line, b"L002\n")

        saved_checkpoint = self.log_file.get_mark_checkpoint()

        self.assertTrue("sequence_id" in saved_checkpoint)
        self.assertTrue("sequence_number" in saved_checkpoint)

        log_config = {"path": self.__path}
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)

        # close file_iterator to prevent unclosed file warnings.
        self.log_file.close()

        self.log_file = LogFileIterator(
            self.__path,
            DEFAULT_CONFIG,
            log_config,
            file_system=self.__file_system,
            checkpoint=saved_checkpoint,
        )
        self.log_file.set_parameters(max_line_length=5, page_size=20)

        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"L003\n")
        self.assertEqual(self.readline().line, b"L004\n")

        self.log_file.close()

    def test_initial_checkpoint(self):
        self.write_file(self.__path, b"L001\n", b"L002\n", b"L003\n", b"L004\n")

        log_config = {"path": self.__path}
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)

        # close file_iterator to prevent unclosed file warnings.
        self.log_file.close()

        self.log_file = LogFileIterator(
            self.__path,
            DEFAULT_CONFIG,
            log_config,
            file_system=self.__file_system,
            checkpoint=LogFileIterator.create_checkpoint(10),
        )
        self.log_file.set_parameters(max_line_length=5, page_size=20)

        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L003\n")
        self.assertEqual(self.readline().line, b"L004\n")

    def test_exceeding_maximum_line_length(self):
        self.append_file(self.__path, b"L00001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L0000")
        self.assertEqual(self.readline().line, b"1\n")
        self.assertEqual(self.readline().line, b"L002\n")

    def test_availabe_bytes(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n", b"L004\n")

        self.scan_for_new_bytes()
        self.assertEqual(self.log_file.available, 20)
        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.log_file.available, 15)
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"L003\n")
        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.log_file.available, 0)

    def test_skip_to_end(self):
        self.append_file(
            self.__path,
            b"L001\n",
            b"L002\n",
            b"L003\n",
            b"L004\n",
            b"L005\n",
            b"L006\n",
        )
        self.scan_for_new_bytes()
        _, first_sequence_number = self.log_file.get_sequence()
        self.assertEqual(self.log_file.available, 30)

        self.assertEqual(self.log_file.advance_to_end(), 30)
        _, second_sequence_number = self.log_file.get_sequence()
        self.assertEqual(30, second_sequence_number)

        self.append_file(self.__path, b"L007\n", b"L008\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L007\n")
        self.assertEqual(self.readline().line, b"L008\n")

    def test_skip_to_end_with_buffer(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n")
        self.scan_for_new_bytes()
        self.assertEqual(self.log_file.available, 15)

        self.assertEqual(self.log_file.advance_to_end(), 15)

        self.append_file(self.__path, b"L004\n", b"L005\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.readline().line, b"L005\n")

    def test_move_position_after_skip_to_end(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n")
        self.scan_for_new_bytes()
        position = self.log_file.tell()

        self.assertEqual(self.log_file.available, 15)

        self.assertEqual(self.log_file.advance_to_end(), 15)

        self.append_file(self.__path, b"L004\n", b"L005\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.readline().line, b"L005\n")

        self.log_file.seek(position)
        self.assertEqual(self.readline().line, b"L001\n")

    def test_bytes_between_positions(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n", b"L004\n")
        self.log_file.scan_for_new_bytes()
        pos1 = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        pos2 = self.log_file.tell()

        self.assertEqual(self.log_file.bytes_between_positions(pos1, pos2), 10)

    def test_scan_for_new_bytes(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n", b"L004\n")
        self.log_file.scan_for_new_bytes()
        self.assertEqual(self.log_file.available, 20)
        self.append_file(self.__path, b"L005\n", b"L006\n")
        self.log_file.scan_for_new_bytes()
        self.assertEqual(self.log_file.available, 30)

        self.move_file(self.__path, self.__path + ".1")
        self.write_file(self.__path, b"L007\n", b"L008\n")
        self.log_file.scan_for_new_bytes()
        self.assertEqual(self.log_file.available, 40)

    def test_prepare_for_inactivity_closes_old_file_handles(self):
        self.append_file(self.__path, b"some lines of text\n")

        open_count = self.log_file.get_open_files_count()
        self.assertEqual(1, open_count)

        modification_time = os.path.getmtime(self.__path)
        modification_time -= DEFAULT_CONFIG.close_old_files_duration_in_seconds + 100
        os.utime(self.__path, (modification_time, modification_time))

        self.log_file.scan_for_new_bytes()
        self.log_file.prepare_for_inactivity()

        open_count = self.log_file.get_open_files_count()
        self.assertEqual(0, open_count)

    def test_last_modification_time(self):
        known_time = time.time()
        os.utime(self.__path, (known_time, known_time))
        self.log_file.scan_for_new_bytes()
        # The numbers might not be perfect because some file systems do not return a mod time with fractional secs.
        self.assertTrue(abs(known_time - self.log_file.last_modification_time) < 1)

    def test_parse_as_json(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(max_line_length=100, page_size=500)
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001"}\n{"log": "L002"}\n')
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001")
        self.assertEqual(self.readline().line, b"L002")

    def test_parse_as_json_with_merged_lines(self):
        self.log_file.close()
        extra = {"merge_json_parsed_lines": True}
        config = _create_configuration(extra)
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}, config=config
        )
        self.log_file.set_parameters(max_line_length=100, page_size=500)
        self.scan_for_new_bytes()
        self.append_file(
            self.__path,
            b'{"log": "L001"}\n{"log": "L002\\n"}\n{"log": "L003"}\n{"log": "L004\\n"}\n',
        )
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001L002\n")
        self.assertEqual(self.readline().line, b"L003L004\n")

    def test_parse_as_json_with_merged_lines_above_max_size(self):
        self.log_file.close()
        extra = {"merge_json_parsed_lines": True}
        config = _create_configuration(extra)
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}, config=config
        )
        self.log_file.set_parameters(
            max_line_length=5, page_size=500, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path,
            b'{"log": "L001"}\n{"log": "L002\\n"}\n{"log": "L003"}\n{"log": "L004\\n"}\n',
        )
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001L")
        self.assertEqual(self.readline().line, b"002\n")
        self.assertEqual(self.readline().line, b"L003L")
        self.assertEqual(self.readline().line, b"004\n")

    def test_parse_as_json_with_merged_lines_timeout(self):
        self.log_file.close()
        extra = {"merge_json_parsed_lines": True}
        config = _create_configuration(extra)
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}, config=config
        )
        self.log_file.set_parameters(max_line_length=100, page_size=500)
        self.scan_for_new_bytes()
        self.append_file(
            self.__path,
            b'{"log": "L001"}\n{"log": "L002\\n"}\n{"log": "L003"}\n{"log": "L004"}\n',
        )
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001L002\n")
        self.assertEqual(self.readline().line, b"")
        self.assertEqual(self.readline(time_advance=6 * 60).line, b"L003L004")

    def test_parse_as_json_timestamp_field(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path,
            b'{"log": "L004", "time": "2015-08-03T09:12:43Z", "foo": "bar"}\n',
        )
        self.scan_for_new_bytes()

        record = self.readline()
        self.assertEqual(record.line, b"L004")
        self.assertEqual(record.timestamp, 1438593163000000000)
        self.assertEqual(record.attrs["raw_timestamp"], "2015-08-03T09:12:43Z")
        self.assertEqual(record.attrs["foo"], "bar")

    def test_parse_as_json_no_raw_timestamp_field(self):
        extra = {"include_raw_timestamp_field": False}
        config = _create_configuration(extra)

        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}, config=config
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path,
            b'{"log": "L004", "time": "2015-08-03T09:12:43Z", "foo": "bar"}\n',
        )
        self.scan_for_new_bytes()

        record = self.readline()
        self.assertEqual(record.line, b"L004")
        self.assertEqual(record.timestamp, 1438593163000000000)
        self.assertTrue("raw_timestamp" not in record.attrs)
        self.assertEqual(record.attrs["foo"], "bar")

    def test_parse_as_cri_timestamp_field(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.log_file.set_parameters(
            max_line_length=60, page_size=60, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path, b"2015-08-03T09:12:43.56064743Z stdout F message\n"
        )
        self.scan_for_new_bytes()

        record = self.readline()
        self.assertEqual(record.line, b"message\n")
        self.assertEqual(record.timestamp, 1438593163560647430)
        self.assertEqual(record.attrs["raw_timestamp"], 1438593163560647430)
        self.assertEqual(record.attrs["stream"], "stdout")

    def test_parse_as_cri_no_raw_timestamp_field(self):
        extra = {"include_raw_timestamp_field": False}
        config = _create_configuration(extra)

        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}, config=config
        )
        self.log_file.set_parameters(
            max_line_length=60, page_size=60, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path, b"2015-08-03T09:12:43.56064743Z stdout F message\n"
        )
        self.scan_for_new_bytes()

        record = self.readline()
        self.assertEqual(record.line, b"message\n")
        self.assertEqual(record.timestamp, 1438593163560647430)
        self.assertTrue("raw_timestamp" not in record.attrs)
        self.assertEqual(record.attrs["stream"], "stdout")

    def test_extend_log_line_parsing(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001"}\n{"log": "L002"}\n')
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001")
        self.assertEqual(self.readline().line, b"L002")

    def test_extend_log_line_parsing_with_line_splitting(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path, b'{"log": "L001L002L003L004"}\n{"log": "L005L006L007"}\n'
        )
        self.scan_for_new_bytes()
        for i in range(1, 5):
            self.assertEqual(self.readline().line, b"L00%d" % i)
            if i < 4:
                self.assertEqual(
                    self.log_file.tell().fragment_offset.bytes_from_start, 12 + 4 * i
                )
            else:
                self.assertIsNone(self.log_file.tell().fragment_offset)

        for i in range(5, 8):
            self.assertEqual(self.readline().line, b"L00%d" % i)
            if i < 7:
                self.assertEqual(
                    self.log_file.tell().fragment_offset.bytes_from_start,
                    12 + 4 * (i - 4),
                )
            else:
                self.assertIsNone(self.log_file.tell().fragment_offset)

    def test_extended_log_line_tell_and_seek(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path, b'{"log": "L001L002L003L004"}\n{"log": "L005L006L007"}\n'
        )
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001")
        self.assertEqual(self.readline().line, b"L002")
        position = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L003")
        self.log_file.seek(position)
        self.assertEqual(self.readline().line, b"L003")

    def test_extended_log_line_tell_and_seek_across_lines(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001L002"}\n{"log": "L003L004"}\n')
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001")
        position = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L002")
        self.assertEqual(self.readline().line, b"L003")
        self.log_file.seek(position)
        self.assertEqual(self.readline().line, b"L002")

    def test_extended_log_line_tell_and_seek_with_marking(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001L002"}\n{"log": "L003L004L005"}\n')
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001")
        self.assertEqual(self.readline().line, b"L002")
        self.assertEqual(self.readline().line, b"L003")
        position_a = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L004")
        position_b = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L005")
        self.log_file.mark(position_a)
        self.log_file.seek(position_b)
        self.assertEqual(self.readline().line, b"L005")

    def test_extended_log_line_checkpoint(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001L002"}\n{"log": "L003L004L005"}\n')
        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001")
        self.assertEqual(self.readline().line, b"L002")
        self.assertEqual(self.readline().line, b"L003")
        self.log_file.mark(self.log_file.tell())

        saved_checkpoint = self.log_file.get_mark_checkpoint()
        self.assertTrue("elp_position" in saved_checkpoint)

        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True},
            checkpoint=saved_checkpoint,
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L004")

    def test_extended_log_line_bytes_between_positions(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001L002L003"}\n')
        self.scan_for_new_bytes()
        start_position = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L001")
        second_position = self.log_file.tell()
        self.assertEqual(
            self.log_file.bytes_between_positions(start_position, second_position), 16
        )
        self.assertEqual(self.readline().line, b"L002")
        third_position = self.log_file.tell()
        self.assertEqual(
            self.log_file.bytes_between_positions(second_position, third_position), 4
        )

    def test_extended_log_line_get_sequence(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001L002L003"}\n')
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001")
        _, first_sequence_number = self.log_file.get_sequence()
        self.assertEqual(self.readline().line, b"L002")
        _, second_sequence_number = self.log_file.get_sequence()
        self.assertGreater(second_sequence_number, first_sequence_number)

    def write_file(self, path, *lines):
        contents = b"".join(lines)
        file_handle = open(path, "wb")
        file_handle.write(contents)
        file_handle.close()

    def append_file(self, path, *lines):
        contents = b"".join(lines)
        file_handle = open(path, "ab")
        file_handle.write(contents)
        file_handle.close()

    def delete_file(self, path):
        self.log_file.prepare_for_inactivity()
        os.remove(path)

    def move_file(self, original_path, new_path):
        self.log_file.prepare_for_inactivity()
        os.rename(original_path, new_path)

    def remove_read_access(self):
        # To simulate losing access to the log file, we just disable access to the whole directory.
        # This is a bit of a cheap hack, but just wanted to make sure this test case is covered.
        self.log_file.prepare_for_inactivity()
        os.chmod(self.__tempdir, 0)

        def restore_callback():
            # we just put back all permissions to restore.
            os.chmod(self.__tempdir, 0o777)

        return restore_callback

    def truncate_file(self, path):
        file_handle = open(path, "w")
        file_handle.truncate(0)
        file_handle.close()


class TestLogFileIteratorEnhancedGrouping(ScalyrTestCase):
    """Reading grouped lines through a `LogFileIterator` with `use_enhanced_line_grouping`."""

    def setUp(self):
        super(TestLogFileIteratorEnhancedGrouping, self).setUp()
        self.__tempdir = tempfile.mkdtemp()
        self.__file_system = FileSystem()
        self.__path = os.path.join(self.__tempdir, "text.txt")
        self.__fake_time = 10

        self.append_file(self.__path, b"")

        self.log_file = self._create_iterator({"path": self.__path})
        self.log_file.set_parameters(max_line_length=5, page_size=20)
        self.scan_for_new_bytes()

    def tearDown(self):
        self.log_file.close()
        shutil.rmtree(self.__tempdir)

    def _create_iterator(self, log_config, config=None):
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        if config is None:
            config = DEFAULT_CONFIG

        return LogFileIterator(
            log_config.get("path", self.__path),
            config,
            log_config,
            file_system=self.__file_system,
        )

    def readline(self, time_advance=10):
        self.__fake_time += time_advance

        return self.log_file.readline(current_time=self.__fake_time)

    def scan_for_new_bytes(self, time_advance=10):
        self.__fake_time += time_advance
        self.log_file.scan_for_new_bytes(current_time=self.__fake_time)

    def append_file(self, path, *lines):
        contents = b"".join(lines)
        file_handle = open(path, "ab")
        file_handle.write(contents)
        file_handle.close()

    def _use_raw_grouping_iterator(self, config, groupers):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "lineGroupers": JsonArray(*groupers)},
            config=config,
        )
        self.log_file.set_parameters(max_line_length=100, page_size=100)
        self.scan_for_new_bytes()

    def _read_lines(self, count, time_advance=10):
        """Returns the lines of the non-empty reads out of `count` reads."""
        lines = [self.readline(time_advance=time_advance).line for _ in range(count)]
        return [line for line in lines if line]

    def _read_halt_before_group_records(self, config):
        """Reads a haltBefore group of raw lines through a real iterator built from `config`."""
        self._use_raw_grouping_iterator(
            config, [JsonObject({"start": "^2026", "haltBefore": "^2026"})]
        )
        self.append_file(self.__path, b"2026 a\n  cont\n2026 b\n2026 c\n2026 d\n")
        self.scan_for_new_bytes()
        return self._read_lines(6, time_advance=100)

    def test_enhanced_line_grouping_flag_selects_the_halt_before_output(self):
        config = _create_configuration({"use_enhanced_line_grouping": True})
        self.assertEqual(
            [b"2026 a\n  cont", b"2026 b\n", b"2026 c\n", b"2026 d\n"],
            self._read_halt_before_group_records(config),
        )
        # With the flag off, the line that ends a haltBefore group is lost
        self.assertEqual(
            [b"2026 a\n  cont\n", b"2026 b\n", b"2026 d\n"],
            self._read_halt_before_group_records(DEFAULT_CONFIG),
        )

    def test_enhanced_line_grouping_trims_the_trailing_line_break_of_raw_groups_only(
        self,
    ):
        config = _create_configuration({"use_enhanced_line_grouping": True})
        self._use_raw_grouping_iterator(config, [DEFAULT_CONTINUE_THROUGH])
        self.append_file(
            self.__path,
            b"--multi\n--continue\n",
            b"single\n",
            b"--multi\n",
            b"end\n",
            b"--multi\r\n--continue\r\n",
            b"single\r\n",
        )
        self.scan_for_new_bytes()

        self.assertEqual(
            [
                b"--multi\n--continue",
                b"single\n",
                b"--multi\n",
                b"end\n",
                b"--multi\r\n--continue",
                b"single\r\n",
            ],
            self._read_lines(8, time_advance=100),
        )

    def test_continue_past_matcher(self):
        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(DEFAULT_CONTINUE_PAST),
        }
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        matcher = LineMatcher.create_line_matchers(log_config, 100, 60)
        self.log_file.set_line_matcher(matcher)
        self.log_file.set_parameters(100, 100)

        expected = b"--multi\\\n--continue\\\n--some more\n"
        expected_next = b"the end\n"
        self.append_file(self.__path, expected, expected_next)
        self.log_file.scan_for_new_bytes()

        self.assertEqual(expected, self.readline().line)
        self.assertEqual(expected_next, self.readline().line)

    def test_halt_before_matcher(self):
        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(DEFAULT_HALT_BEFORE),
        }
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        matcher = LineMatcher.create_line_matchers(log_config, 100, 60)
        self.log_file.set_line_matcher(matcher)
        self.log_file.set_parameters(100, 100)

        expected = b"--begin\n--continue\n"
        expected_next = b"the end\n"
        self.append_file(self.__path, expected, b"--end\n", expected_next)
        self.log_file.scan_for_new_bytes()

        self.assertEqual(expected, self.readline().line)
        self.assertEqual(b"--end\n", self.readline().line)
        self.assertEqual(expected_next, self.readline().line)

    def test_halt_with_matcher(self):
        log_config = {"path": self.__path, "lineGroupers": JsonArray(DEFAULT_HALT_WITH)}
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        matcher = LineMatcher.create_line_matchers(log_config, 100, 60)
        self.log_file.set_line_matcher(matcher)
        self.log_file.set_parameters(100, 100)

        expected = b"--start\n--continue\n--stop\n"
        expected_next = b"the end\n"
        self.append_file(self.__path, expected, expected_next)
        self.log_file.scan_for_new_bytes()

        self.assertEqual(expected, self.readline().line)
        self.assertEqual(expected_next, self.readline().line)

    def test_cri_partial_lines(self):
        timestamp_gen = timestamp_generator(10)
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.scan_for_new_bytes()

        lines = [
            next(timestamp_gen).iso + b" stdout F full_content_1\n",
            next(timestamp_gen).iso + b" stdout P partial_content_1\n",
            next(timestamp_gen).iso + b" stdout F -full_content_2\n",
            next(timestamp_gen).iso + b" stdout F full_content_3\n",
        ]
        self.append_file(self.__path, *lines)

        self.scan_for_new_bytes()

        assert self.readline().line == b"full_content_1\n"
        assert self.readline().line == b"partial_content_1-full_content_2\n"
        assert self.readline().line == b"full_content_3\n"

    def test_cri_empty_lines(self):
        timestamp_gen = timestamp_generator(10)
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.scan_for_new_bytes()

        lines = [
            next(timestamp_gen).iso + b" stdout F full_content_1\n",
            next(timestamp_gen).iso + b" stdout P \n",
            next(timestamp_gen).iso + b" stdout F full_content_2\n",
            next(timestamp_gen).iso + b" stdout F \n",
        ]
        self.append_file(self.__path, *lines)

        self.scan_for_new_bytes()

        assert self.readline().line == b"full_content_1\n"
        assert self.readline().line == b"full_content_2\n"
        assert self.readline().line == b"\n"

    def test_cri_windows_eol(self):
        timestamp_gen = timestamp_generator(10)
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.scan_for_new_bytes()

        lines = [
            next(timestamp_gen).iso + b" stdout F full_content_1\r\n",
            next(timestamp_gen).iso + b" stdout P partial_content_1\r\n",
            next(timestamp_gen).iso + b" stdout F full_content_2\r\n",
            next(timestamp_gen).iso + b" stdout F full_content_3\r\n",
        ]
        self.append_file(self.__path, *lines)

        self.scan_for_new_bytes()

        assert self.readline().line == b"full_content_1\n"
        assert self.readline().line == b"partial_content_1full_content_2\n"
        assert self.readline().line == b"full_content_3\n"

    def test_cri_split_messages_mixed_streams(self):
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.scan_for_new_bytes()

        lines = [
            b"2023-12-20T16:18:41.129027195+00:00 stdout F stdout: line 1\n",
            b"2023-12-20T16:18:41.129027195+00:00 stdout P BEGIN PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:41.129069776+00:00 stderr F stderr: line 1\n",
            b"2023-12-20T16:18:41.129069776+00:00 stderr P BEGIN PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:42.129069776+00:00 stderr P -MIDDLE OF PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:43.186370550+00:00 stdout F -END PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:43.187212946+00:00 stderr F -END PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:43.194095421+00:00 stdout F stdout: line 2\n",
        ]

        self.append_file(self.__path, *lines)

        self.scan_for_new_bytes()

        assert_line(self.readline(), b"stdout: line 1\n", 1703089121129027195, "stdout")
        assert_line(self.readline(), b"stderr: line 1\n", 1703089121129069776, "stderr")
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL_MESSAGE-END PARTIAL_MESSAGE\n",
            1703089121129027195,
            "stdout",
        )
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL_MESSAGE-MIDDLE OF PARTIAL_MESSAGE-END PARTIAL_MESSAGE\n",
            1703089121129069776,
            "stderr",
        )
        assert_line(self.readline(), b"stdout: line 2\n", 1703089123194095421, "stdout")

    def test_cri_split_messages_mixed_streams_small_page_size(self):
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.scan_for_new_bytes()

        lines = [
            b"2023-12-20T16:18:41.129027195+00:00 stdout F stdout: line 1\n",
            b"2023-12-20T16:18:41.129027195+00:00 stdout P BEGIN PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:41.129027195+00:00 stdout P -MIDDLE OF PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:41.129069776+00:00 stderr F stderr: line 1\n",
            b"2023-12-20T16:18:41.129069776+00:00 stderr P BEGIN PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:42.129069776+00:00 stderr P -MIDDLE OF PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:43.186370550+00:00 stdout F -END PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:43.187212946+00:00 stderr F -END PARTIAL_MESSAGE\n",
            b"2023-12-20T16:18:43.194095421+00:00 stdout F stdout: line 2\n",
        ]

        self.append_file(self.__path, *lines)

        self.scan_for_new_bytes()

        assert_line(self.readline(), b"stdout: line 1\n", 1703089121129027195, "stdout")
        assert_line(self.readline(), b"stderr: line 1\n", 1703089121129069776, "stderr")
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL_MESSAGE-MIDDLE OF PARTIAL_MESSAGE-END PARTIAL_MESSAGE\n",
            1703089121129027195,
            "stdout",
        )
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL_MESSAGE-MIDDLE OF PARTIAL_MESSAGE-END PARTIAL_MESSAGE\n",
            1703089121129069776,
            "stderr",
        )
        assert_line(self.readline(), b"stdout: line 2\n", 1703089123194095421, "stdout")

    def test_line_completion_wait_time(self):
        self.log_file = self._create_iterator(
            log_config={"path": self.__path, "parse_format": "cri"},
            config=_create_configuration({"line_completion_wait_time": 0.5}),
        )
        self.scan_for_new_bytes()

        lines = [
            b"2024-01-02T12:27:16.290902843+00:00 " + body
            for body in [
                b"stdout P BEGIN PARTIAL MESSAGE\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stdout P -MIDDLE PARTIAL MESSAGE\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stderr F line 1\n",
                b"stdout F END PARTIAL MESSAGE\n",
            ]
        ]

        self.append_file(self.__path, *lines)

        self.scan_for_new_bytes()

        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL MESSAGE-MIDDLE PARTIAL MESSAGE\n",
            1704198436290902843,
            "stdout",
        )
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(self.readline(), b"line 1\n", 1704198436290902843, "stderr")
        assert_line(
            self.readline(), b"END PARTIAL MESSAGE\n", 1704198436290902843, "stdout"
        )

    def test_cri_skip_un_parseable_lines(self):
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.scan_for_new_bytes()

        timestamp_gen = timestamp_generator(10)

        lines = [
            (next(timestamp_gen), body)
            for body in [
                b"stdout F stdout: line 1\n",
                b"stderr F stderr: line 1\n",
                b"BAD_FORMAT\n",
                b"stdout F stdout: line 2\n",
                b"stderr F stderr: line 2\n",
                b"stderr P BEGIN PARTIAL_MESSAGE\n",
                b"stdout P BEGIN PARTIAL_MESSAGE\n",
                b"BAD_FORMAT\n",
                b"stdout F -END PARTIAL_MESSAGE\n",
                b"stderr F -END PARTIAL_MESSAGE\n",
            ]
        ]

        self.append_file(
            self.__path, *map(lambda line: line[0].iso + b" " + line[1], lines)
        )

        self.scan_for_new_bytes()

        assert_line(self.readline(), b"stdout: line 1\n", lines[0][0].nanos, "stdout")
        assert_line(self.readline(), b"stderr: line 1\n", lines[1][0].nanos, "stderr")
        assert_line(self.readline(), b"stdout: line 2\n", lines[3][0].nanos, "stdout")
        assert_line(self.readline(), b"stderr: line 2\n", lines[4][0].nanos, "stderr")
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL_MESSAGE-END PARTIAL_MESSAGE\n",
            lines[6][0].nanos,
            "stdout",
        )
        assert_line(
            self.readline(),
            b"BEGIN PARTIAL_MESSAGE-END PARTIAL_MESSAGE\n",
            lines[5][0].nanos,
            "stderr",
        )

    def test_multiple_line_groupers(self):
        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(
                DEFAULT_CONTINUE_THROUGH,
                DEFAULT_CONTINUE_PAST,
                DEFAULT_HALT_BEFORE,
                DEFAULT_HALT_WITH,
            ),
        }
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        matcher = LineMatcher.create_line_matchers(log_config, 100, 60)
        self.log_file.set_line_matcher(matcher)
        self.log_file.set_parameters(200, 200)
        expected = [
            b"--multi\n--continue\n--some more\n",
            b"single line\n",
            b"multi\\\n--continue\\\n--some more\n",
            b"single line\n",
            b"--begin\n--continue\n",
            b"--end\n",
            b"--start\n--continue\n--stop\n",
            b"the end\n",
        ]

        self.append_file(self.__path, b"".join(expected))
        self.log_file.scan_for_new_bytes()

        for line in expected:
            self.assertEqual(line, self.readline().line)

    def test_line_groupers_non_utf8_data_errors_strict(self):
        # If errors="strict", code should fail
        LineGrouper.DECODE_ERRORS_VALUE = "strict"

        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(
                DEFAULT_CONTINUE_THROUGH,
                DEFAULT_CONTINUE_PAST,
                DEFAULT_HALT_BEFORE,
                DEFAULT_HALT_WITH,
            ),
        }

        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        matcher = LineMatcher.create_line_matchers(log_config, 100, 60)
        self.log_file.set_line_matcher(matcher)
        self.log_file.set_parameters(200, 200)

        line_data = [
            b"--multi\n--continue\n--\xBA\xDD\\xAT\xA0some more\n",
            b"single line\n",
            b"multi\\\n--\xBA\xDD\\xAT\xA0continue\\\n--some more\n",
            b"single line\n",
            b"--begin\n--continue\xBA\xDD\\xAT\xA0\n",
            b"--end\n",
            b"--start\n--continue\n--stop\n",
            b"the end\n",
        ]

        self.append_file(self.__path, b"".join(line_data))
        self.log_file.scan_for_new_bytes()

        expected_msg = "invalid start byte"
        self.assertRaisesRegex(
            UnicodeDecodeError, expected_msg, lambda: self.readline().line
        )

        result = self.readline().line
        self.assertEqual(result, line_data[1])

        expected_msg = "invalid start byte"
        self.assertRaisesRegex(
            UnicodeDecodeError, expected_msg, lambda: self.readline().line
        )

    def test_line_groupers_non_utf8_data_errors_replace(self):
        # errors="replace"
        LineGrouper.DECODE_ERRORS_VALUE = "replace"

        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(
                DEFAULT_CONTINUE_THROUGH,
                DEFAULT_CONTINUE_PAST,
                DEFAULT_HALT_BEFORE,
                DEFAULT_HALT_WITH,
            ),
        }

        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        matcher = LineMatcher.create_line_matchers(log_config, 100, 60)
        self.log_file.set_line_matcher(matcher)
        self.log_file.set_parameters(200, 200)

        # Lines contains corrupted / bad utf8 sequence
        # UnicodeDecodeError: 'utf-8' codec can't decode byte 0xba in position 2: invalid start byte
        line_data = [
            b"--multi\n--continue\n--\xBA\xDD\\xAT\xA0some more\n",
            b"single line\n",
            b"multi\\\n--\xBA\xDD\\xAT\xA0continue\\\n--some more\n",
            b"single line\n",
            b"--begin\n--continue\xBA\xDD\\xAT\xA0\n",
            b"--end\n",
            b"--start\n--continue\n--stop\n",
            b"the end\n",
        ]
        expected = [
            b"--multi\n--continue\n--\xba\xdd\\xAT\xa0some more\n",
            b"single line\n",
            b"multi\\\n--\xBA\xDD\\xAT\xA0continue\\\n--some more\n",
            b"single line\n",
            b"--begin\n--continue\xba\xdd\\xAT\xa0\n",
            b"--end\n",
            b"--start\n--continue\n--stop\n",
            b"the end\n",
        ]

        self.append_file(self.__path, b"".join(line_data))
        self.log_file.scan_for_new_bytes()

        for line in expected:
            actual_line = self.readline().line
            self.assertEqual(line, actual_line)

    def test_multiple_line_grouper_options(self):
        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(
                JsonObject(
                    {
                        "start": "^--multi",
                        "continueThrough": "^--",
                        "continuePast": "\n",
                    }
                )
            ),
        }
        self.assertRaises(BadConfiguration, DEFAULT_CONFIG.parse_log_config, log_config)

    def test_insufficient_line_grouper_options(self):
        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(JsonObject({"start": "^--multi"})),
        }
        self.assertRaises(BadConfiguration, DEFAULT_CONFIG.parse_log_config, log_config)

    def test_multiple_scans(self):
        self.append_file(
            self.__path,
            b"L001\n",
            b"L002\n",
            b"L003\n",
            b"L004\n",
            b"L005\n",
            b"L006\n",
        )
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.log_file.page_reads, 1)
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"L003\n")
        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.readline().line, b"L005\n")
        self.assertEqual(self.readline().line, b"L006\n")
        self.assertEqual(self.log_file.page_reads, 2)

    def test_no_more_content(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"")

    def test_more_bytes_added(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"")

        self.append_file(self.__path, b"L03\n", b"L04\n")
        _, first_sequence_number = self.log_file.get_sequence()

        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L03\n")
        self.assertEqual(self.readline().line, b"L04\n")
        self.assertEqual(self.readline().line, b"")

        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number > first_sequence_number)

    # Since it cannot keep file handles open when they are deleted, win32 cannot handle this case
    @skipIf(platform.system() == "Windows", "Skipping tests under Windows")
    def test_deleted_file(self):
        _, first_sequence_number = self.log_file.get_sequence()

        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.delete_file(self.__path)

        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"")
        self.assertFalse(self.log_file.at_end)

        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number > first_sequence_number)

        self.scan_for_new_bytes(time_advance=60 * 11)
        self.assertTrue(self.log_file.at_end)

    # Since it cannot keep file handles open when their permissions are changed, win32 cannot handle this case:
    @skipIf(platform.system() == "Windows", "Skipping tests under Windows")
    def test_losing_read_access(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        restore_access = self.remove_read_access()
        os.chmod(self.__tempdir, 0)
        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"")
        self.assertFalse(self.log_file.at_end)

        self.scan_for_new_bytes(time_advance=60 * 11)
        self.assertTrue(self.log_file.at_end)
        restore_access()

    def test_find_copy_truncate_file_number_ext(self):
        # Test find_copy_truncate_file with .1 name rotation scheme
        filename = os.path.basename(self.__path)
        copied_file = os.path.join(self.__tempdir, filename + ".1")
        self.write_file(copied_file, b"")
        located_copy_truncate_file = (
            self.log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file, located_copy_truncate_file)

    def test_find_copy_truncate_file_selection(self):
        # Verify if only appropriate candidate for the copy file is selected..
        filename, ext = os.path.splitext(os.path.basename(self.__path))

        similar_file_path = os.path.join(
            self.__tempdir, filename + "_and_something.txt"
        )
        similar_file_path_date = os.path.join(
            self.__tempdir, filename + "_and_something-20210101"
        )
        similar_file_path_ext = os.path.join(
            self.__tempdir, filename + "_and_something.txt.1"
        )

        copied_file = os.path.join(self.__tempdir, self.__path + ".1")
        self.write_file(copied_file, b"")

        self.write_file(similar_file_path, b"")
        self.write_file(similar_file_path_date, b"")
        self.write_file(similar_file_path_ext, b"")
        located_copy_truncate_file = (
            self.log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file, located_copy_truncate_file)

    def test_find_copy_truncate_file_date_ext(self):
        # Test find_copy_truncate_file with .1 name rotation scheme
        filename = os.path.basename(self.__path)
        copied_file = os.path.join(self.__tempdir, filename + "-20210101")
        self.write_file(copied_file, b"")
        located_copy_truncate_file = (
            self.log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file, located_copy_truncate_file)

    def test_find_copy_truncate_with_ext_option_filename(self):
        # Test find_copy_truncate_file with date rotation scheme
        filename = os.path.join(self.__tempdir, "app.log")
        self.write_file(filename, b"")
        copied_file = os.path.join(self.__tempdir, "app.1.log")
        self.write_file(copied_file, b"")
        app_log_file = self._create_iterator({"path": filename})
        located_copy_truncate_file = (
            app_log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file, located_copy_truncate_file)

    def test_find_copy_truncate_with_ext_dateext_option_filename(self):
        # Test find_copy_truncate_file with date and extension rotation scheme
        filename = os.path.join(self.__tempdir, "app.log")
        self.write_file(filename, b"")
        copied_file = os.path.join(self.__tempdir, "app-20210101.log")
        self.write_file(copied_file, b"")
        app_log_file = self._create_iterator({"path": filename})
        located_copy_truncate_file = (
            app_log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file, located_copy_truncate_file)

    def test_find_copy_truncate_with_ext_and_dateext_option_filename(self):
        # Test find_copy_truncate_file with date rotation scheme
        filename = os.path.join(self.__tempdir, "app.log")
        self.write_file(filename, b"")
        copied_file = os.path.join(self.__tempdir, "app.1.log")
        self.write_file(copied_file, b"")
        app_log_file = self._create_iterator({"path": filename})
        located_copy_truncate_file = (
            app_log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file, located_copy_truncate_file)

    def test_find_copy_truncate_multiple_files(self):
        # Test find_copy_truncate_file with multiple files - most recent file is used
        filename = os.path.basename(self.__path)
        copied_file_2 = os.path.join(self.__tempdir, filename + ".2")
        copied_file_1 = os.path.join(self.__tempdir, filename + ".1")

        self.write_file(copied_file_2, b"")
        # No easy way to modify file ctime from Python, sleep to have later ctime
        time.sleep(0.01)
        self.write_file(copied_file_1, b"")

        located_copy_truncate_file = (
            self.log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(copied_file_1, located_copy_truncate_file)

    def test_find_copy_truncate_compressed_files(self):
        # Test find_copy_truncate_file ignores compressed log files
        filename = os.path.basename(self.__path)
        copied_file_2 = os.path.join(self.__tempdir, filename + ".2.gz")
        copied_file_1 = os.path.join(self.__tempdir, filename + ".1.gz")

        self.write_file(copied_file_2, b"")
        # No easy way to modify file ctime from Python, sleep to have later ctime
        time.sleep(0.01)
        self.write_file(copied_file_1, b"")

        located_copy_truncate_file = (
            self.log_file._LogFileIterator__find_copy_truncate_file()
        )
        self.assertEqual(None, located_copy_truncate_file)

    @skipIf(
        platform.system() == "Windows", "Skipping Linux copy truncate tests on Windows"
    )
    def test_rotated_file_with_copy_truncate(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(b"L001\n", self.readline().line)
        self.assertEqual(b"L002\n", self.readline().line)
        self.assertEqual(b"", self.readline().line)

        _, first_sequence_number = self.log_file.get_sequence()

        # Write additional bytes to file that are not read before copy occurs
        self.append_file(self.__path, b"L003\n")

        # Copy log file
        filename = os.path.basename(self.__path)
        copied_file = os.path.join(self.__tempdir, filename + ".1")
        shutil.copy(self.__path, copied_file)

        # Truncate log file and write new bytes to it
        self.truncate_file(self.__path)
        self.append_file(self.__path, b"L004\n")
        self.scan_for_new_bytes()

        # Verify lines from copied and truncated log file are read
        self.assertEqual(b"L003\n", self.readline().line)
        self.assertEqual(b"L004\n", self.readline().line)
        self.assertEqual(b"", self.readline().line)

        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number > first_sequence_number)

    # Since it cannot keep file handles open when they are deleted/moved, win32 cannot handle this case:
    @skipIf(platform.system() == "Windows", "Skipping tests under Windows")
    def test_rotating_log_file_with_move(self):
        self.append_file(self.__path, b"L001\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"")

        _, first_sequence_number = self.log_file.get_sequence()

        self.append_file(self.__path, b"L002\n", b"L003\n")
        self.move_file(self.__path, self.__path + ".1")
        self.write_file(self.__path, b"L004\n", b"L005\n")
        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L002\n")

        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number > first_sequence_number)

        _, first_sequence_number = self.log_file.get_sequence()
        self.assertEqual(self.readline().line, b"L003\n")
        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number > first_sequence_number)

        _, first_sequence_number = self.log_file.get_sequence()
        self.assertEqual(self.readline().line, b"L004\n")
        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number > first_sequence_number)

        self.assertEqual(self.readline().line, b"L005\n")
        self.assertEqual(self.readline().line, b"")

        self.mark(self.log_file.tell())
        self.assertEqual(self.log_file.get_open_files_count(), 1)

    def test_rotated_file_with_truncation_and_deletion(self):
        # This tests an old bug that caused us problems in production.  Basically, it tests
        # what happens if you truncate a file while you were in the middle of reading it, with
        # new content after it.
        self.append_file(
            self.__path,
            b"L001\n",
            b"L002\n",
            b"L003\n",
            b"L004\n",
            b"L005\n",
            b"L006\n",
            b"L007\n",
            b"L008\n",
        )
        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")

        self.truncate_file(self.__path)
        self.delete_file(self.__path)
        self.write_file(self.__path, b"L009\n", b"L010\n", b"L011\n", b"L012\n")
        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L003\n")
        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.readline().line, b"L009\n")
        self.assertEqual(self.readline().line, b"L010\n")
        self.assertEqual(self.readline().line, b"L011\n")
        self.assertEqual(self.readline().line, b"L012\n")
        self.assertEqual(self.readline().line, b"")

    def test_holes_in_file(self):
        # Since it cannot keep file handles open when they are moved/deleted, win32 cannot handle this case:
        if sys.platform == "win32":
            return

        # This is a more general case of the rotated_file_with_truncation_and_deletion.
        # It essentially creates holes in the virtual file that the __fill_buffer code most correctly
        # deal with.
        # We do this by rotating the log file 3 times.
        # The names of where we rotate the log file to.
        first_portion = os.path.join(self.__tempdir, "first.txt")
        second_portion = os.path.join(self.__tempdir, "second.txt")
        third_portion = os.path.join(self.__tempdir, "third.txt")

        # First rotate.  We need the scan_for_new_bytes to make sure the LogFileIterator notices this file and
        # remembers its file handle.
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.scan_for_new_bytes()
        self.move_file(self.__path, first_portion)

        self.write_file(self.__path, b"L003\n", b"L004\n")
        self.scan_for_new_bytes()
        self.move_file(self.__path, second_portion)

        self.write_file(self.__path, b"L005\n", b"L006\n")
        self.scan_for_new_bytes()
        self.move_file(self.__path, third_portion)

        self.write_file(self.__path, b"L007\n")

        self.scan_for_new_bytes()
        original_position = self.log_file.tell()

        # Read through massively rotated file and verify all of the parts are there.
        self.assertEqual(self.readline().line, b"L001\n")

        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"L003\n")
        _, first_sequence_number = self.log_file.get_sequence()

        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.readline().line, b"L005\n")
        hole_position = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L006\n")
        self.assertEqual(self.readline().line, b"L007\n")
        self.assertEqual(self.readline().line, b"")

        # Now we go back to the begin and read it over again, but this time, remove a few of the portions
        # by truncating them.  In particular, we remove the first_portion to test what happens when we seek to
        # an invalid byte offset.  Also, remove_third_portion to test that we correctly jump offset even after
        # a good chunk of data.
        self.truncate_file(first_portion)
        self.truncate_file(third_portion)

        self.log_file.seek(original_position)

        self.assertEqual(self.readline().line, b"L003\n")
        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number == first_sequence_number)

        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.readline().line, b"L007\n")
        self.assertEqual(self.readline().line, b"")

        # We should also have the same number of bytes that should have been returned for the entire file.
        self.assertEqual(
            self.log_file.bytes_between_positions(
                original_position, self.log_file.tell()
            ),
            35,
        )

        # The buffer should hold L003 to L007.  We next test that if we try to seek to a position that should
        # already be in the buffer but isn't because it is a hole, we get the next line.  Also verify that we
        # did really test this case by making sure no new pages were read into cache.
        page_reads = self.log_file.page_reads

        self.log_file.seek(hole_position)
        self.assertEqual(self.readline().line, b"L007\n")
        self.assertEqual(self.readline().line, b"")

        self.assertEqual(self.log_file.page_reads, page_reads)

    def test_partial_line(self):
        self.append_file(self.__path, b"L001")
        self.assertEqual(self.readline(time_advance=1).line, b"")

        self.scan_for_new_bytes(time_advance=1)
        self.assertEqual(self.readline(time_advance=1).line, b"")

        self.scan_for_new_bytes(time_advance=4)
        self.assertEqual(self.readline().line, b"L001")

    def test_set_position_with_valid_mark(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()

        position = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        _, first_sequence_number = self.log_file.get_sequence()

        self.log_file.seek(position)
        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        _, second_sequence_number = self.log_file.get_sequence()
        self.assertTrue(second_sequence_number == first_sequence_number)

    def test_reuse_position_object_with_tell(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()

        position = self.log_file.tell()
        original = position
        self.assertEqual(self.readline().line, b"L001\n")
        position = self.log_file.tell(dest=position)
        self.assertIs(original, position)
        self.assertEqual(self.readline().line, b"L002\n")

        self.log_file.seek(position)
        self.assertEqual(self.readline().line, b"L002\n")

    def test_mark_does_not_move_position(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        position = self.log_file.tell()
        self.mark(self.log_file.tell())

        self.assertEqual(self.readline().line, b"L003\n")

        self.log_file.seek(position)
        self.assertEqual(self.readline().line, b"L003\n")

    def test_set_invalid_position_after_mark(self):
        self.append_file(self.__path, b"L001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()
        position = self.log_file.tell()

        self.assertEqual(self.readline().line, b"L001\n")

        self.mark(self.log_file.tell())

        self.assertEqual(self.readline().line, b"L002\n")

        self.assertRaises(Exception, self.log_file.seek, position)

    def test_checkpoint(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n", b"L004\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001\n")
        self.mark(self.log_file.tell())
        self.assertEqual(self.readline().line, b"L002\n")

        saved_checkpoint = self.log_file.get_mark_checkpoint()

        self.assertTrue("sequence_id" in saved_checkpoint)
        self.assertTrue("sequence_number" in saved_checkpoint)

        log_config = {"path": self.__path}
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)

        # close file_iterator to prevent unclosed file warnings.
        self.log_file.close()

        self.log_file = LogFileIterator(
            self.__path,
            DEFAULT_CONFIG,
            log_config,
            file_system=self.__file_system,
            checkpoint=saved_checkpoint,
        )
        self.log_file.set_parameters(max_line_length=5, page_size=20)

        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"L003\n")
        self.assertEqual(self.readline().line, b"L004\n")

        self.log_file.close()

    def test_initial_checkpoint(self):
        self.write_file(self.__path, b"L001\n", b"L002\n", b"L003\n", b"L004\n")

        log_config = {"path": self.__path}
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)

        # close file_iterator to prevent unclosed file warnings.
        self.log_file.close()

        self.log_file = LogFileIterator(
            self.__path,
            DEFAULT_CONFIG,
            log_config,
            file_system=self.__file_system,
            checkpoint=LogFileIterator.create_checkpoint(10),
        )
        self.log_file.set_parameters(max_line_length=5, page_size=20)

        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L003\n")
        self.assertEqual(self.readline().line, b"L004\n")

    def test_exceeding_maximum_line_length(self):
        self.append_file(self.__path, b"L00001\n", b"L002\n")
        self.log_file.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L0000")
        self.assertEqual(self.readline().line, b"1\n")
        self.assertEqual(self.readline().line, b"L002\n")

    def test_availabe_bytes(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n", b"L004\n")

        self.scan_for_new_bytes()
        self.assertEqual(self.log_file.available, 20)
        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.log_file.available, 15)
        self.assertEqual(self.readline().line, b"L002\n")
        self.assertEqual(self.readline().line, b"L003\n")
        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.log_file.available, 0)

    def test_skip_to_end(self):
        self.append_file(
            self.__path,
            b"L001\n",
            b"L002\n",
            b"L003\n",
            b"L004\n",
            b"L005\n",
            b"L006\n",
        )
        self.scan_for_new_bytes()
        _, first_sequence_number = self.log_file.get_sequence()
        self.assertEqual(self.log_file.available, 30)

        self.assertEqual(self.log_file.advance_to_end(), 30)
        _, second_sequence_number = self.log_file.get_sequence()
        self.assertEqual(30, second_sequence_number)

        self.append_file(self.__path, b"L007\n", b"L008\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L007\n")
        self.assertEqual(self.readline().line, b"L008\n")

    def test_skip_to_end_with_buffer(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n")
        self.scan_for_new_bytes()
        self.assertEqual(self.log_file.available, 15)

        self.assertEqual(self.log_file.advance_to_end(), 15)

        self.append_file(self.__path, b"L004\n", b"L005\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.readline().line, b"L005\n")

    def test_move_position_after_skip_to_end(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n")
        self.scan_for_new_bytes()
        position = self.log_file.tell()

        self.assertEqual(self.log_file.available, 15)

        self.assertEqual(self.log_file.advance_to_end(), 15)

        self.append_file(self.__path, b"L004\n", b"L005\n")
        self.log_file.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L004\n")
        self.assertEqual(self.readline().line, b"L005\n")

        self.log_file.seek(position)
        self.assertEqual(self.readline().line, b"L001\n")

    def test_bytes_between_positions(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n", b"L004\n")
        self.log_file.scan_for_new_bytes()
        pos1 = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L001\n")
        self.assertEqual(self.readline().line, b"L002\n")
        pos2 = self.log_file.tell()

        self.assertEqual(self.log_file.bytes_between_positions(pos1, pos2), 10)

    def test_scan_for_new_bytes(self):
        self.append_file(self.__path, b"L001\n", b"L002\n", b"L003\n", b"L004\n")
        self.log_file.scan_for_new_bytes()
        self.assertEqual(self.log_file.available, 20)
        self.append_file(self.__path, b"L005\n", b"L006\n")
        self.log_file.scan_for_new_bytes()
        self.assertEqual(self.log_file.available, 30)

        self.move_file(self.__path, self.__path + ".1")
        self.write_file(self.__path, b"L007\n", b"L008\n")
        self.log_file.scan_for_new_bytes()
        self.assertEqual(self.log_file.available, 40)

    def test_prepare_for_inactivity_closes_old_file_handles(self):
        self.append_file(self.__path, b"some lines of text\n")

        open_count = self.log_file.get_open_files_count()
        self.assertEqual(1, open_count)

        modification_time = os.path.getmtime(self.__path)
        modification_time -= DEFAULT_CONFIG.close_old_files_duration_in_seconds + 100
        os.utime(self.__path, (modification_time, modification_time))

        self.log_file.scan_for_new_bytes()
        self.log_file.prepare_for_inactivity()

        open_count = self.log_file.get_open_files_count()
        self.assertEqual(0, open_count)

    def test_last_modification_time(self):
        known_time = time.time()
        os.utime(self.__path, (known_time, known_time))
        self.log_file.scan_for_new_bytes()
        # The numbers might not be perfect because some file systems do not return a mod time with fractional secs.
        self.assertTrue(abs(known_time - self.log_file.last_modification_time) < 1)

    def test_parse_as_json(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(max_line_length=100, page_size=500)
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001"}\n{"log": "L002"}\n')
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001")
        self.assertEqual(self.readline().line, b"L002")

    def test_parse_as_json_with_merged_lines(self):
        self.log_file.close()
        extra = {"merge_json_parsed_lines": True}
        config = _create_configuration(extra)
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}, config=config
        )
        self.log_file.set_parameters(max_line_length=100, page_size=500)
        self.scan_for_new_bytes()
        self.append_file(
            self.__path,
            b'{"log": "L001"}\n{"log": "L002\\n"}\n{"log": "L003"}\n{"log": "L004\\n"}\n',
        )
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001L002\n")
        self.assertEqual(self.readline().line, b"L003L004\n")

    def test_parse_as_json_with_merged_lines_above_max_size(self):
        self.log_file.close()
        extra = {"merge_json_parsed_lines": True}
        config = _create_configuration(extra)
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}, config=config
        )
        self.log_file.set_parameters(
            max_line_length=5, page_size=500, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path,
            b'{"log": "L001"}\n{"log": "L002\\n"}\n{"log": "L003"}\n{"log": "L004\\n"}\n',
        )
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001L")
        self.assertEqual(self.readline().line, b"002\n")
        self.assertEqual(self.readline().line, b"L003L")
        self.assertEqual(self.readline().line, b"004\n")

    def test_parse_as_json_with_merged_lines_timeout(self):
        self.log_file.close()
        extra = {"merge_json_parsed_lines": True}
        config = _create_configuration(extra)
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}, config=config
        )
        self.log_file.set_parameters(max_line_length=100, page_size=500)
        self.scan_for_new_bytes()
        self.append_file(
            self.__path,
            b'{"log": "L001"}\n{"log": "L002\\n"}\n{"log": "L003"}\n{"log": "L004"}\n',
        )
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001L002\n")
        self.assertEqual(self.readline().line, b"")
        self.assertEqual(self.readline(time_advance=6 * 60).line, b"L003L004")

    def test_parse_as_json_timestamp_field(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path,
            b'{"log": "L004", "time": "2015-08-03T09:12:43Z", "foo": "bar"}\n',
        )
        self.scan_for_new_bytes()

        record = self.readline()
        self.assertEqual(record.line, b"L004")
        self.assertEqual(record.timestamp, 1438593163000000000)
        self.assertEqual(record.attrs["raw_timestamp"], "2015-08-03T09:12:43Z")
        self.assertEqual(record.attrs["foo"], "bar")

    def test_parse_as_json_no_raw_timestamp_field(self):
        extra = {"include_raw_timestamp_field": False}
        config = _create_configuration(extra)

        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}, config=config
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path,
            b'{"log": "L004", "time": "2015-08-03T09:12:43Z", "foo": "bar"}\n',
        )
        self.scan_for_new_bytes()

        record = self.readline()
        self.assertEqual(record.line, b"L004")
        self.assertEqual(record.timestamp, 1438593163000000000)
        self.assertTrue("raw_timestamp" not in record.attrs)
        self.assertEqual(record.attrs["foo"], "bar")

    def test_parse_as_cri_timestamp_field(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}
        )
        self.log_file.set_parameters(
            max_line_length=60, page_size=60, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path, b"2015-08-03T09:12:43.56064743Z stdout F message\n"
        )
        self.scan_for_new_bytes()

        record = self.readline()
        self.assertEqual(record.line, b"message\n")
        self.assertEqual(record.timestamp, 1438593163560647430)
        self.assertEqual(record.attrs["raw_timestamp"], 1438593163560647430)
        self.assertEqual(record.attrs["stream"], "stdout")

    def test_parse_as_cri_no_raw_timestamp_field(self):
        extra = {"include_raw_timestamp_field": False}
        config = _create_configuration(extra)

        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_format": "cri"}, config=config
        )
        self.log_file.set_parameters(
            max_line_length=60, page_size=60, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path, b"2015-08-03T09:12:43.56064743Z stdout F message\n"
        )
        self.scan_for_new_bytes()

        record = self.readline()
        self.assertEqual(record.line, b"message\n")
        self.assertEqual(record.timestamp, 1438593163560647430)
        self.assertTrue("raw_timestamp" not in record.attrs)
        self.assertEqual(record.attrs["stream"], "stdout")

    def test_extend_log_line_parsing(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001"}\n{"log": "L002"}\n')
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001")
        self.assertEqual(self.readline().line, b"L002")

    def test_extend_log_line_parsing_with_line_splitting(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path, b'{"log": "L001L002L003L004"}\n{"log": "L005L006L007"}\n'
        )
        self.scan_for_new_bytes()
        for i in range(1, 5):
            self.assertEqual(self.readline().line, b"L00%d" % i)
            if i < 4:
                self.assertEqual(
                    self.log_file.tell().fragment_offset.bytes_from_start, 12 + 4 * i
                )
            else:
                self.assertIsNone(self.log_file.tell().fragment_offset)

        for i in range(5, 8):
            self.assertEqual(self.readline().line, b"L00%d" % i)
            if i < 7:
                self.assertEqual(
                    self.log_file.tell().fragment_offset.bytes_from_start,
                    12 + 4 * (i - 4),
                )
            else:
                self.assertIsNone(self.log_file.tell().fragment_offset)

    def test_extended_log_line_tell_and_seek(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(
            self.__path, b'{"log": "L001L002L003L004"}\n{"log": "L005L006L007"}\n'
        )
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001")
        self.assertEqual(self.readline().line, b"L002")
        position = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L003")
        self.log_file.seek(position)
        self.assertEqual(self.readline().line, b"L003")

    def test_extended_log_line_tell_and_seek_across_lines(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001L002"}\n{"log": "L003L004"}\n')
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001")
        position = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L002")
        self.assertEqual(self.readline().line, b"L003")
        self.log_file.seek(position)
        self.assertEqual(self.readline().line, b"L002")

    def test_extended_log_line_tell_and_seek_with_marking(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001L002"}\n{"log": "L003L004L005"}\n')
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001")
        self.assertEqual(self.readline().line, b"L002")
        self.assertEqual(self.readline().line, b"L003")
        position_a = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L004")
        position_b = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L005")
        self.log_file.mark(position_a)
        self.log_file.seek(position_b)
        self.assertEqual(self.readline().line, b"L005")

    def test_extended_log_line_checkpoint(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001L002"}\n{"log": "L003L004L005"}\n')
        self.scan_for_new_bytes()

        self.assertEqual(self.readline().line, b"L001")
        self.assertEqual(self.readline().line, b"L002")
        self.assertEqual(self.readline().line, b"L003")
        self.log_file.mark(self.log_file.tell())

        saved_checkpoint = self.log_file.get_mark_checkpoint()
        self.assertTrue("elp_position" in saved_checkpoint)

        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True},
            checkpoint=saved_checkpoint,
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L004")

    def test_extended_log_line_bytes_between_positions(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001L002L003"}\n')
        self.scan_for_new_bytes()
        start_position = self.log_file.tell()
        self.assertEqual(self.readline().line, b"L001")
        second_position = self.log_file.tell()
        self.assertEqual(
            self.log_file.bytes_between_positions(start_position, second_position), 16
        )
        self.assertEqual(self.readline().line, b"L002")
        third_position = self.log_file.tell()
        self.assertEqual(
            self.log_file.bytes_between_positions(second_position, third_position), 4
        )

    def test_extended_log_line_get_sequence(self):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "parse_lines_as_json": True}
        )
        self.log_file.set_parameters(
            max_line_length=4, page_size=5, max_extended_line_length=100
        )
        self.scan_for_new_bytes()
        self.append_file(self.__path, b'{"log": "L001L002L003"}\n')
        self.scan_for_new_bytes()
        self.assertEqual(self.readline().line, b"L001")
        _, first_sequence_number = self.log_file.get_sequence()
        self.assertEqual(self.readline().line, b"L002")
        _, second_sequence_number = self.log_file.get_sequence()
        self.assertGreater(second_sequence_number, first_sequence_number)

    def write_file(self, path, *lines):
        contents = b"".join(lines)
        file_handle = open(path, "wb")
        file_handle.write(contents)
        file_handle.close()

    def append_file(self, path, *lines):
        contents = b"".join(lines)
        file_handle = open(path, "ab")
        file_handle.write(contents)
        file_handle.close()

    def delete_file(self, path):
        self.log_file.prepare_for_inactivity()
        os.remove(path)

    def move_file(self, original_path, new_path):
        self.log_file.prepare_for_inactivity()
        os.rename(original_path, new_path)

    def remove_read_access(self):
        # To simulate losing access to the log file, we just disable access to the whole directory.
        # This is a bit of a cheap hack, but just wanted to make sure this test case is covered.
        self.log_file.prepare_for_inactivity()
        os.chmod(self.__tempdir, 0)

        def restore_callback():
            # we just put back all permissions to restore.
            os.chmod(self.__tempdir, 0o777)

        return restore_callback

    def truncate_file(self, path):
        file_handle = open(path, "w")
        file_handle.truncate(0)
        file_handle.close()


class TestLogFileIteratorEnhancedGrouping(ScalyrTestCase):
    """Reading grouped lines through a `LogFileIterator` with `use_enhanced_line_grouping`."""

    def setUp(self):
        super(TestLogFileIteratorEnhancedGrouping, self).setUp()
        self.__tempdir = tempfile.mkdtemp()
        self.__file_system = FileSystem()
        self.__path = os.path.join(self.__tempdir, "text.txt")
        self.__fake_time = 10

        self.append_file(self.__path, b"")

        self.log_file = self._create_iterator({"path": self.__path})
        self.log_file.set_parameters(max_line_length=5, page_size=20)
        self.scan_for_new_bytes()

    def tearDown(self):
        self.log_file.close()
        shutil.rmtree(self.__tempdir)

    def _create_iterator(self, log_config, config=None):
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)
        if config is None:
            config = DEFAULT_CONFIG

        return LogFileIterator(
            log_config.get("path", self.__path),
            config,
            log_config,
            file_system=self.__file_system,
        )

    def readline(self, time_advance=10):
        self.__fake_time += time_advance

        return self.log_file.readline(current_time=self.__fake_time)

    def scan_for_new_bytes(self, time_advance=10):
        self.__fake_time += time_advance
        self.log_file.scan_for_new_bytes(current_time=self.__fake_time)

    def append_file(self, path, *lines):
        contents = b"".join(lines)
        file_handle = open(path, "ab")
        file_handle.write(contents)
        file_handle.close()

    def _use_raw_grouping_iterator(self, config, groupers):
        self.log_file.close()
        self.log_file = self._create_iterator(
            {"path": self.__path, "lineGroupers": JsonArray(*groupers)},
            config=config,
        )
        self.log_file.set_parameters(max_line_length=100, page_size=100)
        self.scan_for_new_bytes()

    def _read_lines(self, count, time_advance=10):
        """Returns the lines of the non-empty reads out of `count` reads."""
        lines = [self.readline(time_advance=time_advance).line for _ in range(count)]
        return [line for line in lines if line]

    def _read_halt_before_group_records(self, config):
        """Reads a haltBefore group of raw lines through a real iterator built from `config`."""
        self._use_raw_grouping_iterator(
            config, [JsonObject({"start": "^2026", "haltBefore": "^2026"})]
        )
        self.append_file(self.__path, b"2026 a\n  cont\n2026 b\n2026 c\n2026 d\n")
        self.scan_for_new_bytes()
        return self._read_lines(6, time_advance=100)

    def test_enhanced_line_grouping_flag_selects_the_halt_before_output(self):
        config = _create_configuration({"use_enhanced_line_grouping": True})
        self.assertEqual(
            [b"2026 a\n  cont", b"2026 b\n", b"2026 c\n", b"2026 d\n"],
            self._read_halt_before_group_records(config),
        )
        # With the flag off, the line that ends a haltBefore group is lost
        self.assertEqual(
            [b"2026 a\n  cont\n", b"2026 b\n", b"2026 d\n"],
            self._read_halt_before_group_records(DEFAULT_CONFIG),
        )

    def test_enhanced_line_grouping_trims_the_trailing_newline_of_raw_groups_only(self):
        config = _create_configuration({"use_enhanced_line_grouping": True})
        self._use_raw_grouping_iterator(config, [DEFAULT_CONTINUE_THROUGH])
        self.append_file(
            self.__path, b"--multi\n--continue\n", b"single\n", b"--multi\n", b"end\n"
        )
        self.scan_for_new_bytes()

        self.assertEqual(
            [b"--multi\n--continue", b"single\n", b"--multi\n", b"end\n"],
            self._read_lines(5, time_advance=100),
        )

    def test_enhanced_line_grouping_trims_a_crlf_group_ending(self):
        config = _create_configuration({"use_enhanced_line_grouping": True})
        self._use_raw_grouping_iterator(config, [DEFAULT_CONTINUE_THROUGH])
        self.append_file(self.__path, b"--multi\r\n--continue\r\n", b"single\r\n")
        self.scan_for_new_bytes()

        self.assertEqual(
            [b"--multi\r\n--continue", b"single\r\n"],
            self._read_lines(3, time_advance=100),
        )

    JAVA_TRACE_GROUPERS = JsonArray(
        JsonObject({"start": r"^java\.", "continueThrough": r"^\s+at "})
    )

    @staticmethod
    def _docker_record(message, stream="stderr", time="2015-08-03T09:12:43.56064743Z"):
        return (
            '{"log": "%s", "stream": "%s", "time": "%s"}\n' % (message, stream, time)
        ).encode("utf-8")

    def _use_json_grouping_iterator(self, enhanced=True, groupers=JAVA_TRACE_GROUPERS):
        self.log_file.close()
        config = _create_configuration({"use_enhanced_line_grouping": enhanced})
        log_config = {"path": self.__path, "parse_lines_as_json": True}
        if groupers is not None:
            log_config["lineGroupers"] = groupers
        self.log_file = self._create_iterator(log_config, config=config)
        self.log_file.set_parameters(max_line_length=1000, page_size=2000)
        self.scan_for_new_bytes()

    def _append_java_trace(self, *extra):
        records = [
            self._docker_record("java.lang.RuntimeException: boom\\n"),
            self._docker_record("\\tat com.foo.Bar\\n"),
            self._docker_record("\\tat com.foo.Baz\\n"),
        ] + list(extra)
        self.append_file(self.__path, *records)
        self.scan_for_new_bytes()
        return records

    def test_json_grouping_matches_the_message_and_joins_the_group(self):
        self._use_json_grouping_iterator()
        records = self._append_java_trace(self._docker_record("next\\n", "stdout"))

        record = self.readline()
        self.assertEqual(
            b"java.lang.RuntimeException: boom\n\tat com.foo.Bar\n\tat com.foo.Baz",
            record.line,
        )
        self.assertEqual(1438593163560647430, record.timestamp)
        self.assertEqual("stderr", record.attrs["stream"])
        self.assertEqual("2015-08-03T09:12:43.56064743Z", record.attrs["raw_timestamp"])
        self.assertEqual(sum(len(r) for r in records[:3]), record.raw_line_len)

        record = self.readline()
        self.assertEqual(b"next\n", record.line)
        self.assertEqual("stdout", record.attrs["stream"])

    def test_json_grouping_includes_an_undecodable_record_as_raw_text(self):
        self._use_json_grouping_iterator()
        self.append_file(
            self.__path,
            self._docker_record("java.lang.RuntimeException: boom\\n"),
            b"\tat not json at all\n",
            self._docker_record("\\tat com.foo.Baz\\n"),
            self._docker_record("next\\n"),
        )
        self.scan_for_new_bytes()

        record = self.readline()
        self.assertEqual(
            b"java.lang.RuntimeException: boom\n\tat not json at all\n\tat com.foo.Baz",
            record.line,
        )
        self.assertEqual(b"next\n", self.readline().line)

    def test_json_grouping_group_is_reread_identically_after_a_seek_back(self):
        self._use_json_grouping_iterator()
        self._append_java_trace(self._docker_record("next\\n"))
        position = self.log_file.tell()

        first = self.readline()
        self.log_file.seek(position)
        again = self.readline()

        self.assertEqual(first.line, again.line)
        self.assertEqual(first.timestamp, again.timestamp)
        self.assertEqual(first.attrs, again.attrs)
        self.assertEqual(first.raw_line_len, again.raw_line_len)

    def test_flag_off_keeps_legacy_per_record_output_for_json_and_cri(self):
        for fmt, use_iterator in (
            ("json", self._use_json_grouping_iterator),
            ("cri", self._use_cri_grouping_iterator),
        ):
            use_iterator(enhanced=False)
            self.append_file(
                self.__path,
                self._record(fmt, "java.lang.RuntimeException: boom"),
                self._record(fmt, "\tat com.foo.Bar"),
            )
            self.scan_for_new_bytes()
            self.assertEqual(
                b"java.lang.RuntimeException: boom\n", self.readline().line, fmt
            )
            self.assertEqual(b"\tat com.foo.Bar\n", self.readline().line, fmt)

    def test_message_extractor_is_only_built_for_json_and_cri_with_groupers_and_flag(
        self,
    ):
        json_logs = {"parse_lines_as_json": True}
        cri_logs = {"parse_format": "cri"}
        groupers = self.JAVA_TRACE_GROUPERS
        for enhanced, format_config, groupers_config, expect_extractor in [
            (True, json_logs, groupers, True),
            (False, json_logs, groupers, False),
            (True, json_logs, None, False),
            (True, {"parse_lines_as_json": False}, groupers, False),
            (True, cri_logs, groupers, True),
            (False, cri_logs, groupers, False),
            (True, cri_logs, None, False),
        ]:
            self.log_file.close()
            config = _create_configuration({"use_enhanced_line_grouping": enhanced})
            log_config = dict(format_config, path=self.__path)
            if groupers_config is not None:
                log_config["lineGroupers"] = groupers_config
            with mock.patch.object(
                LineMatcher,
                "create_line_matchers",
                wraps=LineMatcher.create_line_matchers,
            ) as create:
                self.log_file = self._create_iterator(log_config, config=config)
            extractor = create.call_args[1].get("message_extractor")
            self.assertEqual(expect_extractor, extractor is not None, log_config)

    @staticmethod
    def _cri_record(
        message, stream="stderr", tag="F", time="2015-08-03T09:12:43.56064743Z"
    ):
        return ("%s %s %s %s\n" % (time, stream, tag, message)).encode("utf-8")

    def _use_cri_grouping_iterator(self, enhanced=True):
        self.log_file.close()
        config = _create_configuration({"use_enhanced_line_grouping": enhanced})
        self.log_file = self._create_iterator(
            {
                "path": self.__path,
                "parse_format": "cri",
                "lineGroupers": self.JAVA_TRACE_GROUPERS,
            },
            config=config,
        )
        self.log_file.set_parameters(
            max_line_length=1000, page_size=2000, max_extended_line_length=2000
        )
        self.scan_for_new_bytes()

    def test_cri_grouping_joins_the_group_and_keeps_first_record_metadata(self):
        self._use_cri_grouping_iterator()
        self.append_file(
            self.__path,
            self._cri_record("java.lang.RuntimeException: boom"),
            self._cri_record(
                "\tat com.foo.Bar", stream="stdout", time="2015-08-03T09:12:44.0Z"
            ),
            self._cri_record("next", "stdout"),
        )
        self.scan_for_new_bytes()

        # Records group by adjacency, so the group has the first record's stream and timestamp
        record = self.readline()
        self.assertEqual(
            b"java.lang.RuntimeException: boom\n\tat com.foo.Bar", record.line
        )
        self.assertEqual(1438593163560647430, record.timestamp)
        self.assertEqual("stderr", record.attrs["stream"])
        self.assertEqual(1438593163560647430, record.attrs["raw_timestamp"])
        record = self.readline()
        self.assertEqual(b"next\n", record.line)
        self.assertEqual("stdout", record.attrs["stream"])

    def test_cri_grouping_partial_fragments_lose_nothing_but_do_not_group(self):
        # Fragments are matched individually, so they do not group, but no message is lost
        self._use_cri_grouping_iterator()
        self.append_file(
            self.__path,
            self._cri_record("java.lang.Runtime", tag="P"),
            self._cri_record("Exception: boom"),
            self._cri_record("\tat com.foo.Bar"),
            self._cri_record("next"),
        )
        self.scan_for_new_bytes()

        self.assertEqual(
            [
                b"java.lang.RuntimeException: boom\n",
                b"\tat com.foo.Bar\n",
                b"next\n",
            ],
            self._read_lines(5),
        )

    def test_cri_grouping_skips_an_unparsable_record_without_raising(self):
        self._use_cri_grouping_iterator()
        self.append_file(
            self.__path,
            self._cri_record("java.lang.RuntimeException: boom"),
            b"\tat this is not a cri record\n",
            self._cri_record("\tat com.foo.Baz"),
            self._cri_record("next"),
        )
        self.scan_for_new_bytes()

        record = self.readline()
        self.assertEqual(
            b"java.lang.RuntimeException: boom\n\tat com.foo.Baz", record.line
        )

    def test_grouped_container_records_over_the_byte_budget_lose_and_corrupt_nothing(
        self,
    ):
        # A group larger than the matcher's byte budget ends at a record boundary, not in the middle of a record
        for fmt in ("json", "cri"):
            config = _create_configuration(
                {
                    "use_enhanced_line_grouping": True,
                    "max_line_size": 1000,
                    "internal_parse_max_line_size": 1500,
                }
            )
            self.log_file.close()
            self.log_file = self._create_iterator(
                {
                    "path": self.__path,
                    "parse_format": fmt,
                    "lineGroupers": JsonArray(
                        JsonObject({"start": r"^\S", "continueThrough": r"^\s+"})
                    ),
                },
                config=config,
            )
            self.log_file.set_parameters(
                max_line_length=1000, page_size=4000, max_extended_line_length=1500
            )
            self.scan_for_new_bytes()
            records = [self._record(fmt, "START")] + [
                self._record(fmt, "\\tat x.mtok%d(X.java:%d)" % (n, n))
                for n in range(60)
            ]
            self.append_file(self.__path, *records, self._record(fmt, "END"))
            self.scan_for_new_bytes()

            text = [
                line.decode("utf-8")
                for line in self._read_lines(200, time_advance=100)
            ]
            joined = "\n".join(text)
            self.assertGreater(len(text), 2, fmt)
            for n in range(60):
                self.assertEqual(1, joined.count("mtok%d(" % n), (fmt, n))
            self.assertNotIn("stderr", joined, fmt)
            self.assertNotIn('"log"', joined, fmt)

    @staticmethod
    def _record(fmt, message):
        if fmt == "json":
            return TestLogFileIteratorEnhancedGrouping._docker_record(
                message.replace("\t", "\\t") + "\\n"
            )
        return TestLogFileIteratorEnhancedGrouping._cri_record(message)


class TestLogLineRedactor(ScalyrTestCase):
    def _run_case(self, redactor, line, expected_line, expected_redaction):
        (result_line, redacted) = redactor.process_line(line)
        self.assertEqual(result_line, expected_line)
        self.assertEqual(redacted, expected_redaction)

    def test_basic_redaction(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule("password", "fake")

        self._run_case(redactor, "auth=password", "auth=fake", True)
        self._run_case(redactor, "another line password", "another line fake", True)
        self._run_case(redactor, "do not touch", "do not touch", False)

    def test_multiple_redactions_in_line(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule("password", "fake")

        self._run_case(
            redactor, "auth=password foo=password", "auth=fake foo=fake", True
        )

    def test_regular_expression_redaction(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule("password=.*", "password=fake")

        self._run_case(
            redactor,
            "login attempt password=czerwin",
            "login attempt password=fake",
            True,
        )

    def test_regular_expression_with_capture_group(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule("secret(.*)=.*", "secret\\1=fake")

        self._run_case(
            redactor, "foo secretoption=czerwin", "foo secretoption=fake", True
        )

    @skipIf(
        sys.version_info >= (3, 0, 0),
        "`unmatched group` issue with `sub` and `subn` not present on python 3",
    )
    def test_regular_expression_with_unmatched_capture_group(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule('secret(.*)=.*(;|("))', "secret\\1=fake\\3")

        self._run_case(redactor, "foo secretoption=czerwin;", "", True)

    def test_unicode_redactions(self):
        redacter = LogLineRedacter("/var/fake_log")
        # 2->TODO there is a bugfix of 're.subn' in  python3.7 and higher.
        # Empty matches for the pattern are replaced when adjacent to a previous non-empty match.
        # on python3.6 and below it works incorrect and returns "bb...bb" but it should return "bb..bbbbbb" and it does so in python3.7+
        redacter.add_redaction_rule("(.+)", "bb\\1bb")

        # build the utf8 string
        utf8_string = unichr(8230)
        expected = "bb" + utf8_string + "bb"

        # go go go
        self._run_case(redacter, utf8_string, expected, True)

    def test_multiple_redactions2(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule("secret(.*)=.*", "secret\\1=fake")

        self._run_case(
            redactor,
            "foo password=steve secretoption=czerwin",
            "foo password=steve secretoption=fake",
            True,
        )
        self._run_case(
            redactor,
            "foo password=steve secretoption=czerwin",
            "foo password=steve secretoption=fake",
            True,
        )

    def test_customer_case(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule(
            "(access_token|ccNumber|ccSecurityCode|ccExpirationMonth|ccExpirationYear|pwdField|passwordConfirm|"
            "challengeAnswer|code|taxVat|password[0-9]?|pwd|newpwd[0-9]?Field|currentField|security_answer[0-9]|"
            "tinnumber)=[^&]*",
            "",
        )

        self._run_case(
            redactor,
            '[11/May/2012:16:20:54 -0400] "GET /api2/profiles/api_contractor?'
            'access_token=E|foo&catId=10179&mode=basic HTTP/1.1" 200 2045',
            '[11/May/2012:16:20:54 -0400] "GET /api2/profiles/api_contractor?'
            '&catId=10179&mode=basic HTTP/1.1" 200 2045',
            True,
        )

        self._run_case(
            redactor,
            '[11/May/2012:16:20:54 -0400] "GET /api2/profiles/api_contractor?'
            'access_token=E|foo&newpwd5Field=10179&mode=basic HTTP/1.1" 200 2045',
            '[11/May/2012:16:20:54 -0400] "GET /api2/profiles/api_contractor?&&mode=basic'
            ' HTTP/1.1" 200 2045',
            True,
        )

    def test_basic_redaction_hash_no_salt(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule("(password)", "\\H1")

        self._run_case(
            redactor, "auth=password", "auth=%s" % (md5_hexdigest("password")), True
        )
        self._run_case(
            redactor,
            "another line password",
            "another line %s" % (md5_hexdigest("password")),
            True,
        )

    def test_basic_redaction_hash_with_salt(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule("(password)", "\\H1", hash_salt="himalayan-salt")

        self._run_case(
            redactor,
            "auth=password",
            "auth=%s" % (md5_hexdigest("password" + "himalayan-salt")),
            True,
        )
        self._run_case(
            redactor,
            "another line password",
            "another line %s" % (md5_hexdigest("password" + "himalayan-salt")),
            True,
        )

    def test_multiple_redactions_in_line_with_hash(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule("(password)", "\\H1")

        self._run_case(
            redactor,
            "auth=password foo=password",
            "auth=%s foo=%s" % (md5_hexdigest("password"), md5_hexdigest("password")),
            True,
        )

    def test_multiple_redactions_in_line_with_hash_with_unicode(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule("(password)", "\\H1")

        self._run_case(
            redactor,
            unichr(8230) + "auth=password foo=password",
            unichr(8230)
            + "auth=%s foo=%s" % (md5_hexdigest("password"), md5_hexdigest("password")),
            True,
        )

    def test_single_regular_expression_redaction_with_hash(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule("secret(.*)=([a-z]+).*", "secret\\1=\\H2")
        self._run_case(
            redactor,
            "sometext.... secretoption=czerwin",
            "sometext.... secretoption=%s" % (md5_hexdigest("czerwin")),
            True,
        )

    def test_single_regular_expression_redaction_with_multiple_hashes(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule(
            "secret(.*)=([a-z]+) ([a-z]+) ([a-z]+)", "secret\\1=\\H2 \\H3 \\H4"
        )
        self._run_case(
            redactor,
            "sometext.... secretoption=czerwin abc def",
            "sometext.... secretoption=%s %s %s"
            % (md5_hexdigest("czerwin"), md5_hexdigest("abc"), md5_hexdigest("def")),
            True,
        )

    def test_single_regular_expression_redaction_with_multiple_hashes_including_h1(
        self,
    ):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule(
            "([a-z]+)=([a-z]+) ([a-z]+) ([a-z]+)", "\\H1=\\H2 \\H3 \\H4"
        )
        self._run_case(
            redactor,
            "sometext.... xxx=yyy abc def",
            "sometext.... %s=%s %s %s"
            % (
                md5_hexdigest("xxx"),
                md5_hexdigest("yyy"),
                md5_hexdigest("abc"),
                md5_hexdigest("def"),
            ),
            True,
        )

    def test_multiple_regular_expression_redaction_with_hash_single_group(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule(r"secret(.*?)=([a-z]+\s?)", "secret\\1=\\H2")
        self._run_case(
            redactor,
            "sometext.... secretoption=czerwin ,moretextsecretbar=xxx ,andsecret123=saurabh",
            "sometext.... secretoption=%s,moretextsecretbar=%s,andsecret123=%s"
            % (
                md5_hexdigest("czerwin "),
                md5_hexdigest("xxx "),
                md5_hexdigest("saurabh"),
            ),
            True,
        )

    def test_multiple_regular_expression_redaction_with_hash_single_group_order_flipped(
        self,
    ):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule(r"secret(.*?)=([a-z]+\s?)", "secret\\2=\\H1")
        self._run_case(
            redactor,
            "sometext.... secretoption=czerwin ,andsecret123=saurabh",
            "sometext.... secretczerwin =%s,andsecretsaurabh=%s"
            % (
                md5_hexdigest("option"),
                md5_hexdigest("123"),
            ),
            True,
        )

    def test_multiple_regular_expression_redaction_with_hash_multiple_groups(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule(
            r"secret_([\w]+)=([\w]+)__([\w]+)", "secret_\\H1=\\H2__\\H3"
        )
        self._run_case(
            redactor,
            "sometext.... secret_a1=a2__a3 , secret_b1=b2__b3 , secret_c1=c2__c3",
            "sometext.... secret_%s=%s__%s , secret_%s=%s__%s , secret_%s=%s__%s"
            % (
                md5_hexdigest("a1"),
                md5_hexdigest("a2"),
                md5_hexdigest("a3"),
                md5_hexdigest("b1"),
                md5_hexdigest("b2"),
                md5_hexdigest("b3"),
                md5_hexdigest("c1"),
                md5_hexdigest("c2"),
                md5_hexdigest("c3"),
            ),
            True,
        )

    def test_multiple_regular_expression_AGENT_140(self):

        lead_text = "2019-05-14 17:54:41 192.168.1.45 GET /main/Service/MyKastleAjaxService.svc/js - 443 "
        trail_text = " 178.211.3.102 Mozilla/5.0+(Windows+NT+10.0;+Win64;+x64)+AppleWebKit/537.36+(KHTML,+like+Gecko)+Chrome/52.0.2743.116+Safari/537.36+Edge/15.15063 304 0 0 277 1192 93"
        redactor = LogLineRedacter("/var/fake_log")
        lead_text = ""
        trail_text = ""
        redactor.add_redaction_rule(
            r"([\w\.]+)@([\w\.]+)\.([\w]{2,4})", "\\H1 \\H2 \\H3"
        )
        self._run_case(
            redactor,
            lead_text + "xxx.yyy@aaa.bbb.com" + trail_text,
            lead_text
            + "%s %s %s"
            % (
                md5_hexdigest("xxx.yyy"),
                md5_hexdigest("aaa.bbb"),
                md5_hexdigest("com"),
            )
            + trail_text,
            True,
        )

    def test_single_regular_expression_redaction_with_hash_no_indicator(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule("secret(.*)=([a-z]+).*", "secret\\1=\\2")
        self._run_case(
            redactor,
            "sometext.... secretoption=czerwin",
            "sometext.... secretoption=czerwin",
            True,
        )

    def test_basic_group_non_hash_case(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule("userInfo=([^ ]+) [^ ]+", "userInfo=\\1")
        self._run_case(
            redactor, "userInfo=saurabh abcd1234 ", "userInfo=saurabh ", True
        )

    def test_basic_group_hash_case(self):
        redactor = LogLineRedacter("/var/fake_log")
        redactor.add_redaction_rule("userInfo=([^ ]+) [^ ]+", "userInfo=\\H1")
        self._run_case(
            redactor,
            "userInfo=saurabh abcd1234",
            "userInfo=%s" % (md5_hexdigest("saurabh")),
            True,
        )


class TestLogLineSampler(ScalyrTestCase):
    class TestableLogLineSampler(LogLineSampler):
        """
        A subclass of LogLineSampler that allows us to fix the generated random numbers to help with testing.
        """

        def __init__(self):
            super(TestLogLineSampler.TestableLogLineSampler, self).__init__("/fakefile")
            self.__pending_numbers = []

        def _get_next_random(self):
            if len(self.__pending_numbers) > 0:
                return self.__pending_numbers.pop(0)
            else:
                return 0

        def insert_next_number(self, random_number):
            self.__pending_numbers.append(random_number)

    def setUp(self):
        super(TestLogLineSampler, self).setUp()
        self.sampler = TestLogLineSampler.TestableLogLineSampler()

    def test_no_sampling_rules(self):
        sampler = self.sampler

        self.assertEqual(sampler.process_line("One line\n"), 1.0)

    def test_all_pass_rule(self):
        sampler = self.sampler
        sampler.add_rule("INFO", 1.0)

        self.assertEqual(sampler.process_line("INFO Here is a line\n"), 1.0)

    def test_no_pass_rule(self):
        sampler = self.sampler
        sampler.add_rule("INFO", 0.0)

        self.assertTrue(sampler.process_line("INFO Here is a line\n") is None)

    def test_multiple_rules(self):
        sampler = self.sampler
        sampler.add_rule("ERROR", 1.0)
        sampler.add_rule("INFO", 0.0)

        self.assertTrue(sampler.process_line("INFO Here is a line\n") is None)
        self.assertEqual(sampler.process_line("Error Another\n"), 1.0)
        self.assertEqual(sampler.process_line("One more\n"), 1.0)

    def test_rule_with_sampling(self):
        sampler = self.sampler

        sampler.add_rule("INFO", 0.2)
        sampler.insert_next_number(0.4)
        sampler.insert_next_number(0.1)

        self.assertTrue(sampler.process_line("INFO Another\n") is None)
        self.assertEqual(sampler.process_line("INFO Here is a line\n"), 0.2)


class TestLogFileProcessor(ScalyrTestCase):
    def setUp(self):
        super(TestLogFileProcessor, self).setUp()
        self.__tempdir = tempfile.mkdtemp()
        self.__file_system = FileSystem()
        self.__path = os.path.join(self.__tempdir, "text.txt")
        self.__fake_time = 10
        self.log_processor = self._create_processor()

    def tearDown(self):
        self.log_processor.close()
        shutil.rmtree(self.__tempdir)

    def _create_processor(self, close_when_staleness_exceeds=None):
        # Create the processor to test.  We have it do one scan of an empty
        # file so that when we next append lines to it, it will notice it.
        # For now, we create one that does not have any log attributes and only
        # counts the bytes of events messages as the cost.
        self.write_file(self.__path, b"")
        log_config = {"path": self.__path}
        log_config = DEFAULT_CONFIG.parse_log_config(log_config)

        log_processor = LogFileProcessor(
            self.__path,
            DEFAULT_CONFIG,
            log_config,
            file_system=self.__file_system,
            log_attributes={},
            close_when_staleness_exceeds=close_when_staleness_exceeds,
        )
        (completion_callback, buffer_full) = log_processor.perform_processing(
            TestLogFileProcessor.TestAddEventsRequest(), current_time=self.__fake_time
        )
        self.assertFalse(completion_callback(LogFileProcessor.SUCCESS)[0])
        return log_processor

    def test_basic_usage(self):
        log_processor = self.log_processor
        self.append_file(self.__path, b"First line\nSecond line\n")

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(len(events.threads), 1)

        status = log_processor.generate_status()
        self.assertEqual(23, status.total_bytes_pending)
        self.assertEqual(0, status.total_bytes_copied)

        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 23)
        self.assertEqual(2, events.total_events())
        self.assertEqual(events.get_message(0), b"First line\n")
        self.assertEqual(events.get_message(1), b"Second line\n")

        status = log_processor.generate_status()
        self.assertEqual(0, status.total_bytes_pending)
        self.assertEqual(23, status.total_bytes_copied)

        # Add some more text to make sure it appears.
        self.append_file(self.__path, b"Third line\n")

        log_processor.scan_for_new_bytes(current_time=self.__fake_time)

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        status = log_processor.generate_status()
        self.assertEqual(11, status.total_bytes_pending)
        self.assertEqual(23, status.total_bytes_copied)

        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 11)
        self.assertEqual(events.get_message(0), b"Third line\n")

        status = log_processor.generate_status()
        self.assertEqual(0, status.total_bytes_pending)
        self.assertEqual(34, status.total_bytes_copied)

    def test_negative_skipped_bytes_when_add_event_fails(self):

        message = b"a string of 20bytes\nanother string with more than 20 bytes\n"
        self.append_file(self.__path, message)

        status = self.log_processor.generate_status()
        self.assertEqual(0, status.total_bytes_skipped)

        events = TestLogFileProcessor.TestAddEventsRequest(limit=1)
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )
        completion_callback(LogFileProcessor.SUCCESS)
        self.assertEqual(1, events.total_events())

        status = self.log_processor.generate_status()
        self.assertEqual(0, status.total_bytes_skipped)

    def test_negative_skipped_bytes_when_add_thread_fails(self):

        message = b"a string of 20bytes\nanother string with more than 20 bytes\n"
        self.append_file(self.__path, message)

        status = self.log_processor.generate_status()
        self.assertEqual(0, status.total_bytes_skipped)

        events = TestLogFileProcessor.TestAddEventsRequest(thread_limit=0)
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )
        completion_callback(LogFileProcessor.SUCCESS)
        self.assertEqual(0, events.total_events())

        status = self.log_processor.generate_status()
        self.assertEqual(0, status.total_bytes_skipped)

    def test_max_log_offset_size_within_max_log_offset_size_no_checkpoint(self):
        # with no checkpoint, the LogFileProcessor should use max_log_offset_size
        # as the maximum readback distance.  This test checks we log messages
        # within that size
        extra = {
            "max_log_offset_size": 20,
            "max_existing_log_offset_size": 10,
            "disable_max_send_rate_enforcement_overrides": True,
        }

        config = _create_configuration(extra)

        log_config = {"path": self.__path}
        self._set_new_log_processor(config, log_config, None)
        self.log_processor.set_max_log_offset_size(20)

        expected = b"a string of 20bytes\n"
        self.append_file(self.__path, expected)

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(1, events.total_events())
        self.assertEqual(expected, events.get_message(0))

    def test_max_log_offset_size_over_max_log_offset_size_no_checkpoint(self):
        # with no checkpoint, the LogFileProcessor should use max_log_offset_size
        # as the maximum readback distance. This test checks we skip to the end of
        # the file if the max_log_offset_size is exceeded
        extra = {
            "max_log_offset_size": 20,
            "max_existing_log_offset_size": 30,
            "disable_max_send_rate_enforcement_overrides": True,
        }
        config = _create_configuration(extra)

        log_config = {"path": self.__path}
        self._set_new_log_processor(config, log_config)
        self.log_processor.set_max_log_offset_size(20)

        expected = b"a string of 21 bytes\n"
        self.append_file(self.__path, expected)

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(0, events.total_events())

    def test_max_log_offset_size_within_max_log_offset_size_no_pending_files(self):
        # If a checkpoint doesn't contain any pending files, then we haven't seen
        # this file before and, the LogFileProcessor should use max_log_offset_size
        # as the maximum readback distance.  This test checks we log messages
        # within that size
        extra = {
            "max_log_offset_size": 20,
            "max_existing_log_offset_size": 10,
            "disable_max_send_rate_enforcement_overrides": True,
        }

        config = _create_configuration(extra)

        log_config = {"path": self.__path}

        checkpoint = {"initial_position": 0}

        self._set_new_log_processor(config, log_config, checkpoint)
        self.log_processor.set_max_log_offset_size(20)

        expected = b"a string of 20bytes\n"
        self.append_file(self.__path, expected)

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(1, events.total_events())
        self.assertEqual(expected, events.get_message(0))

    def test_max_log_offset_size_over_max_log_offset_size_no_pending_files(self):
        # If a checkpoint doesn't contain any pending files, then we haven't seen
        # this file before and, the LogFileProcessor should use max_log_offset_size
        # as the maximum readback distance.  This test checks we skip to the end
        # of the file if max_log_offset_size is exceeded
        extra = {
            "max_log_offset_size": 20,
            "max_existing_log_offset_size": 30,
            "disable_max_send_rate_enforcement_overrides": True,
        }
        config = _create_configuration(extra)

        log_config = {"path": self.__path}
        checkpoint = {"initial_position": 0}
        self._set_new_log_processor(config, log_config, checkpoint)
        self.log_processor.set_max_log_offset_size(20)

        expected = b"a string of 21 bytes\n"
        self.append_file(self.__path, expected)

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(0, events.total_events())

    def test_parse_as_json_does_cause_incorrect_bytes_skipped_count(self):

        config = _create_configuration()
        log_config = {"path": self.__path, "parse_lines_as_json": True}
        self._set_new_log_processor(config, log_config, None)

        json = b'{ "abc": "def", "log": "this is a log message" }\n'
        self.append_file(self.__path, json)

        status = self.log_processor.generate_status()
        self.assertEqual(0, status.total_bytes_skipped)

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )
        self.assertEqual(1, events.total_events())

        completion_callback(LogFileProcessor.SUCCESS)
        status = self.log_processor.generate_status()
        self.assertEqual(0, status.total_bytes_skipped)

    def test_max_existing_log_offset_size_within_max_log_offset_size(self):
        # If a checkpoint contains pending files, then we have seen
        # this file before and, the LogFileProcessor should use max_existing_log_offset_size
        # as the maximum readback distance.  This test checks we log messages within
        # that size
        self.append_file(self.__path, b"some random bytes\n")
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )
        self.assertEqual(1, events.total_events())

        checkpoint = self.log_processor.get_checkpoint()

        extra = {
            "max_log_offset_size": 10,  # set to low value so test will fail if this is used
            "max_existing_log_offset_size": 20,
            "disable_max_send_rate_enforcement_overrides": True,
        }
        config = _create_configuration(extra)

        log_config = {"path": self.__path}

        self._set_new_log_processor(config, log_config, checkpoint)

        expected = b"a string of 20bytes\n"
        self.append_file(self.__path, expected)
        self.log_processor.scan_for_new_bytes()

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(1, events.total_events())
        self.assertEqual(expected, events.get_message(0))

    def test_max_existing_log_offset_size_over_max_existing_log_offset_size(self):
        # If a checkpoint contains pending files, then we have seen
        # this file before and, the LogFileProcessor should use max_existing_log_offset_size
        # as the maximum readback distance.  This test checks we skip to the end
        # of the file if max_log_offset_size is exceeded
        self.append_file(self.__path, b"some random bytes\n")
        self.log_processor.scan_for_new_bytes()
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )
        self.assertEqual(1, events.total_events())

        checkpoint = self.log_processor.get_checkpoint()

        extra = {
            "max_log_offset_size": 100,  # set to high value to test will fail if this is used
            "max_existing_log_offset_size": 20,
            "disable_max_send_rate_enforcement_overrides": True,
        }
        config = _create_configuration(extra)

        log_config = {"path": self.__path}

        self._set_new_log_processor(config, log_config, checkpoint)

        expected = b"a string of 21 bytes\n"
        self.append_file(self.__path, expected)
        self.log_processor.scan_for_new_bytes()

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(0, events.total_events())

    def test_max_log_offset_size_set_to_max_existing_log_offset_size_after_perform_processing(
        self,
    ):
        extra = {
            "max_log_offset_size": 20,
            "max_existing_log_offset_size": 30,
            "disable_max_send_rate_enforcement_overrides": True,
        }

        config = _create_configuration(extra)

        log_config = {"path": self.__path}
        self._set_new_log_processor(config, log_config, checkpoint=None)
        self.log_processor.set_max_log_offset_size(20)

        expected = b"a string of 20bytes\n"
        self.append_file(self.__path, expected)

        self.log_processor.set_max_log_offset_size(extra["max_log_offset_size"])
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(1, events.total_events())
        self.assertEqual(expected, events.get_message(0))

        expected = b"a string of almost 30 bytes\n"
        self.append_file(self.__path, expected)
        self.log_processor.scan_for_new_bytes()

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(1, events.total_events())
        self.assertEqual(expected, events.get_message(0))

    def test_fail_and_retry(self):
        log_processor = self.log_processor
        self.append_file(self.__path, b"First line\nSecond line\n")

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(2, events.total_events())
        self.assertEqual(events.get_message(0), b"First line\n")
        self.assertEqual(events.get_message(1), b"Second line\n")

        self.assertFalse(completion_callback(LogFileProcessor.FAIL_AND_RETRY)[0])

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 23)
        self.assertEqual(2, events.total_events())
        self.assertEqual(events.get_message(0), b"First line\n")
        self.assertEqual(events.get_message(1), b"Second line\n")

    def test_fail_and_drop(self):
        log_processor = self.log_processor
        self.append_file(self.__path, b"First line\nSecond line\n")

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(2, events.total_events())
        self.assertEqual(events.get_message(0), b"First line\n")
        self.assertEqual(events.get_message(1), b"Second line\n")

        self.assertFalse(completion_callback(LogFileProcessor.FAIL_AND_DROP)[0])

        # Add some more text to make sure it appears.
        self.append_file(self.__path, b"Third line\n")

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 11)
        self.assertEqual(1, events.total_events())
        self.assertEqual(events.get_message(0), b"Third line\n")

    def _set_new_log_processor(self, config, log_config, checkpoint=None):
        # create a new log processer and do an initial scan, because we need a line grouper
        log_config = config.parse_log_config(log_config)

        # close file_iterator to prevent unclosed file warnings.
        self.log_processor.close()

        self.log_processor = LogFileProcessor(
            self.__path,
            config,
            log_config,
            file_system=self.__file_system,
            log_attributes={},
            checkpoint=checkpoint,
        )
        if checkpoint is None:
            # Do not create/overwrite log file if checkpoint file is present
            # checkpoint file contains offsets to existing file
            self.write_file(self.__path, b"")

        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            TestLogFileProcessor.TestAddEventsRequest(), current_time=self.__fake_time
        )
        self.assertFalse(completion_callback(LogFileProcessor.SUCCESS)[0])

    def test_grouping_rules(self):
        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(DEFAULT_CONTINUE_THROUGH),
        }
        self._set_new_log_processor(DEFAULT_CONFIG, log_config)
        expected = b"--multi\n--continue\n--some more\n"
        last_line = b"the end\n"

        self.append_file(self.__path, expected + last_line)

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 39)
        self.assertEqual(expected, events.get_message(0))

    def test_random_coin_flip_sampling_rules(self):

        log_processor = self.log_processor
        self.log_processor.add_sampler("ERROR", 1)
        self.log_processor.add_sampler("INFO", 0.5)

        # 10 ERROR and 10 INFO lines.
        log_content = b"\n".join([b"ERROR_%i\nINFO_%i" % (i, i) for i in range(10)])

        self.append_file(self.__path, log_content)

        log_processor.scan_for_new_bytes()

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)

        self.assertEqual(10, len(events.events))

        status = self.log_processor.generate_status()

        # dropped 'INFO' lines count must be between [0, 10]
        self.assertTrue(0 <= status.total_lines_dropped_by_sampling <= 10)

    def test_grouping_and_sampling_rules(self):
        log_config = {
            "path": self.__path,
            "lineGroupers": JsonArray(DEFAULT_CONTINUE_THROUGH),
        }
        self._set_new_log_processor(DEFAULT_CONFIG, log_config)
        expected = b"--multi\n--continue\n--some more\n"
        last_line = b"the end\n"

        # pass any line that has continue and drop any other lines
        self.log_processor.add_sampler("continue", 1)
        self.log_processor.add_sampler(".*", 0)

        self.append_file(self.__path, expected + last_line)

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = self.log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 31)
        self.assertEqual(expected, events.get_message(0))

    def test_sampling_rule(self):
        log_processor = self.log_processor
        log_processor.add_sampler("INFO", 0)
        log_processor.add_sampler("ERROR", 1)

        self.append_file(self.__path, b"INFO First line\nERROR Second line\n")

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 18)
        self.assertEqual(events.get_message(0), b"ERROR Second line\n")

    def test_redaction_rule(self):
        log_processor = self.log_processor
        log_processor.add_redacter("password=[^&]+", "password=foo")

        self.append_file(self.__path, b"GET /foo&password=FakePassword&start=true\n")

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 33)
        self.assertEqual(events.get_message(0), b"GET /foo&password=foo&start=true\n")

    def test_hashed_redaction_in_middle_of_line(self):
        # Testing for #AGENT-83 indicated that redaction rules with hashing was truncating
        # lines after the end of the final hash.  This is an explicit test to catch that
        # problem
        log_processor = self.log_processor
        log_processor.add_redacter('"([A-F0-9]{32})(\\.app1.)"', '"*****\\H2"')

        line_base = b'127.0.0.1 - - [15/Apr/2019:16:30:42 -0700] "GET /10/ HTTP/1.1" 200 113020 "-" "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_10_4) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/73.0.3683.86 Safari/537.36" D=63388 R=app1b/- '

        line_unredacted = (
            line_base + b'"0123456789ABCDEF0123456789ABCDEF.app1b" something extra\n'
        )
        line_expected = (
            line_base + b'"*****9e174c63530b55ef27fcbfdbdde9c403" something extra\n'
        )
        self.append_file(self.__path, line_unredacted)

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(1, events.total_events())
        self.assertEqual(line_expected, events.get_message(0))

    def test_hashed_redaction_with_non_redacted_lines(self):
        # Test for when a redaction rule with hashing is used, to make sure that
        # lines that don't match the hash are still returned.  See #AGENT-83
        log_processor = self.log_processor
        log_processor.add_redacter('"([A-F0-9]{32})(\\.app1.)"', '"*****\\H2"')

        line_base = b'127.0.0.1 - - [15/Apr/2019:16:30:42 -0700] "GET /10/ HTTP/1.1" 200 113020 "-" "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_10_4) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/73.0.3683.86 Safari/537.36" D=63388 R=app1b/- '

        line_unredacted = line_base + b'"0123456789ABCDEF0123456789ABCDEF.app1b"\n'
        line_expected = line_base + b'"*****9e174c63530b55ef27fcbfdbdde9c403"\n'
        self.append_file(self.__path, b"ello\n", line_unredacted)

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(2, events.total_events())
        self.assertEqual(b"ello\n", events.get_message(0))
        self.assertEqual(line_expected, events.get_message(1))

    def test_redacting_utf8(self):

        # build this manually following a similar process to the main agent, because this will create
        # redaction rules that are unicode strings
        path = self.__path
        extra = {
            "logs": [
                {
                    "path": path,
                    "redaction_rules": [
                        {"match_expression": "aa(.*)aa", "replacement": "bb\\1bb"}
                    ],
                }
            ]
        }

        config = _create_configuration(extra)
        log_config = {}
        for entry in config.log_configs:
            if entry["path"] == path:
                log_config = entry.copy()

        log_config = config.parse_log_config(log_config)
        log_processor = LogFileProcessor(
            path, config, log_config, file_system=self.__file_system
        )
        for rule in log_config["redaction_rules"]:
            log_processor.add_redacter(rule["match_expression"], rule["replacement"])
        log_processor.perform_processing(
            TestLogFileProcessor.TestAddEventsRequest(), current_time=self.__fake_time
        )

        # create a utf8 string that will cause conflict when matched/replaced against a unicode string
        utf8_string = ("aa" + unichr(8230) + "aa").encode("utf-8")
        self.append_file(self.__path, utf8_string + b"\n")

        # read the log
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        # make sure everything is good
        expected = ("bb" + unichr(8230) + "bb\n").encode("utf-8")
        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 8)
        self.assertEqual(events.get_message(0), expected)

        # close file_iterator to prevent unclosed file warnings.
        log_processor.close()

    def test_signals_deletion(self):
        log_processor = self.log_processor

        # Delete the file.
        os.remove(self.__path)

        # We won't signal that the file processor should be deleted until 10 mins have passed.
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertFalse(completion_callback(LogFileProcessor.SUCCESS)[0])
        self.assertEqual(0, events.total_events())

        self.__fake_time += 9 * 60
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertFalse(completion_callback(LogFileProcessor.SUCCESS)[0])

        self.__fake_time += 62
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertTrue(completion_callback(LogFileProcessor.SUCCESS)[0])

    def test_signals_deletion_due_to_staleness(self):
        log_processor = self._create_processor(close_when_staleness_exceeds=300)

        # Have to manually set the modification time to the fake time so we are comparing apples to apples.
        os.utime(self.__path, (self.__fake_time, self.__fake_time))

        # The processor won't signal it is ready to be removed until 5 mins have passed.
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 0)
        self.assertEqual(0, events.total_events())

        self.__fake_time += 4 * 60
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertFalse(completion_callback(LogFileProcessor.SUCCESS)[0])

        self.__fake_time += 62
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertTrue(completion_callback(LogFileProcessor.SUCCESS)[0])

    def test_log_attributes(self):
        attribs = {"host": "scalyr-1"}
        vals = {"path": self.__path, "attributes": JsonObject(attribs)}
        log_config = DEFAULT_CONFIG.parse_log_config(vals)
        log_processor = LogFileProcessor(
            self.__path,
            DEFAULT_CONFIG,
            log_config,
            file_system=self.__file_system,
            log_attributes=attribs,
        )
        log_processor.perform_processing(
            TestLogFileProcessor.TestAddEventsRequest(), current_time=self.__fake_time
        )

        self.append_file(self.__path, b"First line\nSecond line\n")

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 23)
        self.assertEqual(events.total_events(), 2)
        self.assertEqual("scalyr-1", events.events[0].attrs["host"])
        self.assertEqual("scalyr-1", events.events[1].attrs["host"])

        # close file_iterator to prevent unclosed file warnings.
        log_processor.close()

    def test_unique_id(self):
        first_thread_id = LogFileProcessor.generate_unique_id()
        self.assertTrue(first_thread_id.startswith("log_"))
        sequence = int(first_thread_id[4:])
        self.assertTrue(sequence > 0)
        self.assertEqual(first_thread_id, "log_%d" % sequence)
        self.assertEqual(
            LogFileProcessor.generate_unique_id(), "log_%d" % (sequence + 1)
        )

    def test_thread_id_fails_to_be_added(self):
        log_processor = self.log_processor
        self.append_file(self.__path, b"First line\nSecond line\n")

        # Make sure if adding the thread id in fails, then unread the lines and reset everything to normal.
        # We can see if it is normal by making sure the lines are read in the next successful call.
        events = TestLogFileProcessor.TestAddEventsRequest(thread_limit=0)
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 0)
        self.assertEqual(0, events.total_events())
        self.assertEqual(len(events.threads), 0)

        # Now have a succuessful call and make sure we get the lines.
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 23)
        self.assertEqual(2, events.total_events())
        self.assertEqual(events.get_message(0), b"First line\n")
        self.assertEqual(events.get_message(1), b"Second line\n")
        self.assertEqual(len(events.threads), 1)

    def test_sequence_id_and_number(self):
        log_processor = self.log_processor
        self.append_file(self.__path, b"First line\n")

        events = TestLogFileProcessor.TestAddEventsRequest()

        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(1, events.total_events())
        first_sid, first_sn, sd = events.get_sequence(0)

        self.assertTrue(first_sid is not None)
        self.assertTrue(first_sn is not None)
        self.assertEqual(None, sd)

    def test_sequence_delta(self):
        log_processor = self.log_processor
        second_line = b"second line\n"
        expected_delta = len(second_line)
        self.append_file(self.__path, b"First line\n")
        self.append_file(self.__path, second_line)

        events = TestLogFileProcessor.TestAddEventsRequest()

        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(2, events.total_events())
        first_sid, first_sn, sd = events.get_sequence(0)

        second_sid, second_sn, sd = events.get_sequence(1)
        self.assertEqual(None, second_sid)
        self.assertEqual(None, second_sn)
        self.assertEqual(expected_delta, sd)

    def test_sequence_reset(self):
        config = _create_configuration({"max_sequence_number": 20})

        log_config = {"path": self.__path}
        log_config = config.parse_log_config(log_config)

        log_processor = LogFileProcessor(
            self.__path,
            config,
            log_config,
            file_system=self.__file_system,
            log_attributes={},
        )
        self.write_file(self.__path, b"")
        (completion_callback, buffer_full) = log_processor.perform_processing(
            TestLogFileProcessor.TestAddEventsRequest(), current_time=self.__fake_time
        )
        self.assertFalse(completion_callback(LogFileProcessor.SUCCESS)[0])

        first_line = b"the first line\n"
        second_line = b"second line\n"

        self.append_file(self.__path, first_line)
        self.append_file(self.__path, second_line)
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )
        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 27)

        self.assertEqual(2, events.total_events())

        first_sid, _, _ = events.get_sequence(0)

        third_line = b"third line\n"
        self.append_file(self.__path, third_line)

        log_processor.scan_for_new_bytes(current_time=self.__fake_time)

        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )
        close, bytes_copied = completion_callback(LogFileProcessor.SUCCESS)
        self.assertFalse(close)
        self.assertEqual(bytes_copied, 11)

        self.assertEqual(1, events.total_events())

        third_sid, third_sn, third_sd = events.get_sequence(0)

        self.assertNotEqual(first_sid, third_sid)
        self.assertNotEqual(None, third_sid)
        self.assertNotEqual(None, third_sn)
        self.assertEqual(None, third_sd)

        # close file_iterator to prevent unclosed file warnings.
        log_processor.close()

    def test_sequence_id_is_string(self):
        # test if UUID is a string, to make sure it can be handled by json
        log_processor = self.log_processor
        self.append_file(self.__path, b"First line\n")

        events = TestLogFileProcessor.TestAddEventsRequest()

        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )

        self.assertEqual(1, events.total_events())
        first_sid, _, _ = events.get_sequence(0)
        self.assertTrue(isinstance(first_sid, six.binary_type))

    def test_closed_not_closed(self):
        log_processor = self.log_processor
        self.append_file(self.__path, b"First line\n")
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )
        completion_callback(LogFileProcessor.SUCCESS)
        log_processor.generate_status()

        self.assertFalse(log_processor.is_closed())

    def test_is_closed_bytes_pending(self):
        log_processor = self.log_processor
        log_processor.close_at_eof()
        self.append_file(self.__path, b"First line\n")
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )
        completion_callback(LogFileProcessor.SUCCESS)
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )
        self.append_file(self.__path, b"Second line\n")
        log_processor.scan_for_new_bytes()
        completion_callback(LogFileProcessor.SUCCESS)
        log_processor.generate_status()

        self.assertFalse(log_processor.is_closed())

    def test_is_closed_bytes_read_non_zero(self):
        log_processor = self.log_processor
        log_processor.close_at_eof()
        self.append_file(self.__path, b"First line\n")
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )
        completion_callback(LogFileProcessor.SUCCESS)
        log_processor.generate_status()

        self.assertFalse(log_processor.is_closed())

    def test_is_closed_yes(self):
        log_processor = self.log_processor
        log_processor.close_at_eof()
        self.append_file(self.__path, b"First line\n")
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )
        completion_callback(LogFileProcessor.SUCCESS)
        (completion_callback, buffer_full) = log_processor.perform_processing(
            events, current_time=self.__fake_time
        )
        completion_callback(LogFileProcessor.SUCCESS)
        log_processor.generate_status()

        self.assertTrue(log_processor.is_closed())

    def write_file(self, path, *lines):
        contents = b"".join(lines)
        file_handle = open(path, "wb")
        file_handle.write(contents)
        file_handle.close()

    def append_file(self, path, *lines):
        contents = b"".join(lines)
        file_handle = open(path, "ab")
        file_handle.write(contents)
        file_handle.close()

    class TestAddEventsRequest(object):
        def __init__(self, limit=10, thread_limit=10):
            self.events = []
            self.__limit = limit
            self.__thread_limit = thread_limit
            self.threads = {}
            self.logs = {}
            self.__event_sequencer = EventSequencer()

        def add_event(
            self, event, timestamp=None, sequence_id=None, sequence_number=None
        ):
            if len(self.events) < self.__limit:
                self.__event_sequencer.add_sequence_fields(
                    event, sequence_id, sequence_number
                )
                self.events.append(event)
                return True
            else:
                return False

        def position(self):
            return [len(self.events), dict(self.threads)]

        def set_position(self, position):
            self.events = self.events[0 : position[0]]
            self.threads = position[1]

        def add_thread(self, thread_id, thread_name):
            if self.__thread_limit == len(self.threads):
                return False
            self.threads[thread_id] = thread_name
            return True

        def add_log_and_thread(self, thread_id, thread_name, log_attr):
            if self.__thread_limit == len(self.threads):
                return False
            self.threads[thread_id] = thread_name
            self.logs[thread_id] = log_attr
            return True

        def get_message(self, index):
            """Returns the message field from an events object."""
            return self.events[index].message

        def get_sequence(self, index):
            return (
                self.events[index].sequence_id,
                self.events[index].sequence_number,
                self.events[index].sequence_number_delta,
            )

        def total_events(self):
            return len(self.events)

        def increment_timing_data(self, **key_values):
            pass


class TestLogMatcher(ScalyrTestCase):
    def setUp(self):
        super(TestLogMatcher, self).setUp()
        self.__config = _create_configuration()

        self.__tempdir = tempfile.mkdtemp()

        # Create directories for recursive ** globbing
        self.__directory_aa = os.path.join(self.__tempdir, "recursive", "a", "a")
        self.__directory_ab = os.path.join(self.__tempdir, "recursive", "a", "b")
        os.makedirs(self.__directory_aa)
        os.makedirs(self.__directory_ab)

        self.__file_system = FileSystem()
        self.__path_one = os.path.join(self.__tempdir, "text.txt")
        self.__path_two = os.path.join(self.__tempdir, "text_two.txt")
        self.__path_three = os.path.join(self.__directory_aa, "aa.txt")
        self.__path_four = os.path.join(self.__directory_ab, "ab.txt")

        self.__glob_one = os.path.join(self.__tempdir, "*.txt")
        self.__glob_two = os.path.join(self.__tempdir, "*two.txt")
        self.__glob_recursive = os.path.join(self.__tempdir, "recursive/**/*")

        self._create_file(self.__path_one)
        self._create_file(self.__path_two)
        self._create_file(self.__path_three)
        self._create_file(self.__path_four)

        self.__fake_time = 10

    def tearDown(self):
        shutil.rmtree(self.__tempdir)

    def test_matches_glob(self):
        matcher = LogMatcher(self.__config, self._create_log_config(self.__glob_one))
        processors = matcher.find_matches("WORKER_ID_0", PathWorkerIdDict(), dict())
        self.assertEqual(len(processors), 2)

        self._close_processors(processors)

    def test_matches_restricted_glob(self):
        matcher = LogMatcher(self.__config, self._create_log_config(self.__glob_two))
        processors = matcher.find_matches("WORKER_ID_0", PathWorkerIdDict(), dict())
        self.assertEqual(len(processors), 1)

        self._close_processors(processors)

    def test_matches_recursive_glob(self):
        # Recursive "**" glob patterns are only supported on Python 2.6 and above.
        matcher = LogMatcher(
            self.__config, self._create_log_config(self.__glob_recursive)
        )
        processors = matcher.find_matches("WORKER_ID_0", PathWorkerIdDict(), dict())
        self.assertEqual(len(processors), 2)
        self.assertEqual(processors[0].get_log_path(), self.__path_three)
        self.assertEqual(processors[1].get_log_path(), self.__path_four)

        self._close_processors(processors)

    def test_ignores_stale_file(self):
        staleness_threshold = 300  # 5 mins
        current_time = time.time()
        stale_time = current_time - staleness_threshold - 10

        self._set_mod_date(self.__path_one, current_time)
        self._set_mod_date(self.__path_two, stale_time)

        matcher = LogMatcher(
            self.__config,
            self._create_log_config(
                self.__glob_one,
                ignore_stale_files=True,
                staleness_threshold_secs=staleness_threshold,
            ),
        )
        processors = matcher.find_matches("WORKER_ID_0", PathWorkerIdDict(), dict())
        self.assertEqual(len(processors), 1)

        self._close_processors(processors)

    def test_rename_string_basename(self):
        config = self._create_log_config(self.__path_one)
        config["rename_logfile"] = "/scalyr/test/$BASENAME"

        matcher = LogMatcher(self.__config, config)

        processors = matcher.find_matches("WORKER_ID_0", PathWorkerIdDict(), dict())
        self.assertEqual(len(processors), 1)

        attrs = processors[0]._LogFileProcessor__base_event.attrs

        self.assertEqual("/scalyr/test/text.txt", attrs["logfile"])
        self.assertEqual(self.__path_one, attrs["original_file"])

    def test_rename_string_basename_no_ext(self):
        config = self._create_log_config(self.__path_one)
        config["rename_logfile"] = "/scalyr/test/$BASENAME_NO_EXT.huzzah"

        matcher = LogMatcher(self.__config, config)

        processors = matcher.find_matches("WORKER_ID_0", PathWorkerIdDict(), dict())
        self.assertEqual(len(processors), 1)

        attrs = processors[0]._LogFileProcessor__base_event.attrs

        self.assertEqual("/scalyr/test/text.huzzah", attrs["logfile"])
        self.assertEqual(self.__path_one, attrs["original_file"])

    def test_rename_string_path(self):
        config = self._create_log_config(self.__path_one)
        config["rename_logfile"] = "/scalyr/test/$PATH2/$PATH1/log.log"

        path = self.__path_one.split(os.sep)

        matcher = LogMatcher(self.__config, config)

        processors = matcher.find_matches("WORKER_ID_0", PathWorkerIdDict(), dict())
        self.assertEqual(len(processors), 1)

        attrs = processors[0]._LogFileProcessor__base_event.attrs

        self.assertEqual(
            "/scalyr/test/%s/%s/log.log" % (path[2], path[1]), attrs["logfile"]
        )
        self.assertEqual(self.__path_one, attrs["original_file"])

    def test_rename_string_invalid_path(self):
        config = self._create_log_config(self.__path_one)
        config["rename_logfile"] = "/scalyr/test/$PATH2/$PATH10/log.log"

        matcher = LogMatcher(self.__config, config)

        processors = matcher.find_matches("WORKER_ID_0", PathWorkerIdDict(), dict())
        self.assertEqual(len(processors), 1)

        attrs = processors[0]._LogFileProcessor__base_event.attrs

        self.assertEqual(self.__path_one, attrs["logfile"])
        self.assertFalse("original_file" in attrs)

    @skipIf(platform.system() == "Windows", "Skipping Linux Monitor tests on Windows")
    def test_rename_regex(self):
        config = self._create_log_config(self.__path_one)
        config["rename_logfile"] = JsonObject(
            {"match": "/(.*)/.*/(.*)", "replacement": "/scalyr/test/\\1/\\2"}
        )

        matcher = LogMatcher(self.__config, config)

        processors = matcher.find_matches("WORKER_ID_0", PathWorkerIdDict(), dict())
        self.assertEqual(len(processors), 1)

        attrs = processors[0]._LogFileProcessor__base_event.attrs

        # the temp directory is auto-generated, so it's not possible to
        # assert the actual path, we can however match the pre-folder and file name
        self.assertEqual("text.txt", attrs["logfile"].split(os.sep)[-1])
        if platform.system() != "Windows":
            # NOTE: On windows path will Contains C:\Users prefix...
            self.assertEqual(["scalyr", "test"], attrs["logfile"].split(os.sep)[1:3])

        self.assertEqual(self.__path_one, attrs["original_file"])

    def test_rename_regex_invalid_match(self):
        config = self._create_log_config(self.__path_one)
        config["rename_logfile"] = JsonObject(
            {"match": "/(.*)/.*/(.*[)", "replacement": "/scalyr/test/\\1/\\2"}
        )

        matcher = LogMatcher(self.__config, config)

        processors = matcher.find_matches("WORKER_ID_0", PathWorkerIdDict(), dict())
        self.assertEqual(len(processors), 1)

        attrs = processors[0]._LogFileProcessor__base_event.attrs

        self.assertEqual(self.__path_one, attrs["logfile"])
        self.assertFalse("original_file" in attrs)

    def test_rename_regex_invalid_replacement(self):
        config = self._create_log_config(self.__path_one)
        config["rename_logfile"] = JsonObject(
            {"match": "/(.*)/.*/(.*)", "replacement": "/scalyr/test/\\3/\\2"}
        )

        matcher = LogMatcher(self.__config, config)

        processors = matcher.find_matches("WORKER_ID_0", PathWorkerIdDict(), dict())
        self.assertEqual(len(processors), 1)

        attrs = processors[0]._LogFileProcessor__base_event.attrs

        self.assertEqual(self.__path_one, attrs["logfile"])
        self.assertFalse("original_file" in attrs)

    def test_rename_regex_empty(self):
        config = self._create_log_config(self.__path_one)

        matcher = LogMatcher(self.__config, config)

        processors = matcher.find_matches("WORKER_ID_0", PathWorkerIdDict(), dict())
        self.assertEqual(len(processors), 1)

        attrs = processors[0]._LogFileProcessor__base_event.attrs

        self.assertEqual(self.__path_one, attrs["logfile"])
        self.assertFalse("original_file" in attrs)

    def test_is_finished_unprocessed(self):
        config = self._create_log_config(self.__path_one)
        matcher = LogMatcher(self.__config, config)
        matcher.finish()
        self.assertFalse(matcher.is_finished())

    def test_is_finished_processors_not_finished(self):
        config = self._create_log_config(self.__path_one)
        self.append_file(self.__path_one, b"First line\n")
        matcher = LogMatcher(self.__config, config)
        matcher.finish()
        processors = matcher.find_matches(
            "WORKER_ID_0", PathWorkerIdDict(), dict(), copy_at_index_zero=True
        )

        self.assertFalse(matcher.is_finished())

        self._close_processors(processors)

    def test_is_finished_yes(self):
        config = self._create_log_config(self.__path_one)
        self.append_file(self.__path_one, b"First line\n")
        matcher = LogMatcher(self.__config, config)
        matcher.finish()
        processors = matcher.find_matches(
            "WORKER_ID_0", PathWorkerIdDict(), dict(), copy_at_index_zero=True
        )

        for p in processors:
            p.scan_for_new_bytes()
            events = TestLogFileProcessor.TestAddEventsRequest()
            (completion_callback, buffer_full) = p.perform_processing(
                events, current_time=self.__fake_time
            )
            completion_callback(LogFileProcessor.SUCCESS)
            (completion_callback, buffer_full) = p.perform_processing(
                events, current_time=self.__fake_time
            )
            completion_callback(LogFileProcessor.SUCCESS)

        self.assertTrue(matcher.is_finished())

        self._close_processors(processors)

    def test_find_matches_if_completely_finished(self):
        config = self._create_log_config(self.__path_one)
        self.append_file(self.__path_one, b"First line\n")
        matcher = LogMatcher(self.__config, config)
        matcher.finish()
        processors = matcher.find_matches(
            "WORKER_ID_0", PathWorkerIdDict(), dict(), copy_at_index_zero=True
        )

        for p in processors:
            p.scan_for_new_bytes()
            events = TestLogFileProcessor.TestAddEventsRequest()
            (completion_callback, buffer_full) = p.perform_processing(
                events, current_time=self.__fake_time
            )
            completion_callback(LogFileProcessor.SUCCESS)
            (completion_callback, buffer_full) = p.perform_processing(
                events, current_time=self.__fake_time
            )
            completion_callback(LogFileProcessor.SUCCESS)

        self._close_processors(processors)

        new_processors = matcher.find_matches(
            "WORKER_ID_0", PathWorkerIdDict(), dict(), copy_at_index_zero=True
        )
        self.assertEqual(0, len(new_processors))
        self._close_processors(new_processors)

    def test_find_matches_with_exclude(self):
        config = self._create_log_config(self.__path_one, exclude=[self.__path_one])
        self.append_file(self.__path_one, b"First line\n")
        matcher = LogMatcher(self.__config, config)
        matcher.finish()
        processors = matcher.find_matches(
            "WORKER_ID_0", PathWorkerIdDict(), dict(), copy_at_index_zero=True
        )

        self.assertEqual(0, len(processors))

    def test_with_reduction_rules_in_config(self):
        reduction_rule = JsonObject(**{"match_expression": "My", "replacement": "Your"})
        config = self._create_log_config(
            self.__path_one, redaction_rules=[reduction_rule]
        )
        self.append_file(self.__path_one, b"My line\n")
        matcher = LogMatcher(self.__config, config)
        matcher.finish()
        processors = matcher.find_matches(
            "WORKER_ID_0", PathWorkerIdDict(), dict(), copy_at_index_zero=True
        )

        processor = processors[0]

        processor.scan_for_new_bytes()
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = processor.perform_processing(
            events, current_time=self.__fake_time
        )

        completion_callback(LogFileProcessor.SUCCESS)

        self.assertEqual(b"Your line\n", events.get_message(0))

        self._close_processors(processors)

    def test_with_sampling_rules_in_config(self):
        sampling_rule = JsonObject(
            **{"match_expression": "Second_line", "sampling_rate": 0}
        )
        config = self._create_log_config(
            self.__path_one, sampling_rules=[sampling_rule]
        )
        self.append_file(self.__path_one, b"First line\n", b"Second_line\n")
        matcher = LogMatcher(self.__config, config)
        matcher.finish()
        processors = matcher.find_matches(
            "WORKER_ID_0", PathWorkerIdDict(), dict(), copy_at_index_zero=True
        )

        processor = processors[0]

        processor.scan_for_new_bytes()
        events = TestLogFileProcessor.TestAddEventsRequest()
        (completion_callback, buffer_full) = processor.perform_processing(
            events, current_time=self.__fake_time
        )

        completion_callback(LogFileProcessor.SUCCESS)

        status = processor.generate_status()

        self.assertEqual(1, status.total_lines_dropped_by_sampling)

        self.assertEqual(b"First line\n", events.get_message(0))

        self._close_processors(processors)

    def test_generate_status(self):
        config = self._create_log_config(self.__path_one)
        self.append_file(self.__path_one, b"First line\n", b"Second_line\n")
        matcher = LogMatcher(self.__config, config)
        matcher.finish()

        processors = matcher.find_matches(
            "WORKER_ID_0", PathWorkerIdDict(), dict(), copy_at_index_zero=True
        )

        status = matcher.generate_status()

        self.assertEqual(self.__path_one, status.log_path)
        self.assertEqual(1, len(status.log_processors_status))

        self._close_processors(processors)

    def _close_processors(self, processors):
        for x in processors:
            x.close()

    def _set_mod_date(self, file_path, mod_time):
        os.utime(file_path, (mod_time, mod_time))

    def _create_file(self, file_path):
        fp = open(file_path, "w")
        fp.close()

    def append_file(self, path, *lines):
        contents = b"".join(lines)
        file_handle = open(path, "ab")
        file_handle.write(contents)
        file_handle.close()

    def _create_log_config(
        self,
        path,
        ignore_stale_files=False,
        staleness_threshold_secs=None,
        exclude=None,
        redaction_rules=None,
        sampling_rules=None,
    ):
        redaction_rules = redaction_rules or []
        exclude = exclude or []
        sampling_rules = sampling_rules or []
        return dict(
            path=path,
            attributes=dict(),
            lineGroupers=[],
            redaction_rules=redaction_rules,
            sampling_rules=sampling_rules,
            exclude=exclude or [],
            ignore_stale_files=ignore_stale_files,
            staleness_threshold_secs=staleness_threshold_secs,
        )


def _create_configuration(extra=None):
    """Creates a blank configuration file with default values for testing.

    @return: The configuration object
    @rtype: Configuration
    """
    config_dir = tempfile.mkdtemp()
    config_file = os.path.join(config_dir, "agentConfig.json")
    config_fragments_dir = os.path.join(config_dir, "configs.d")
    os.makedirs(config_fragments_dir)

    payload = {"api_key": "fake"}
    if extra is not None:
        payload.update(extra)

    fp = open(config_file, "w")
    fp.write(scalyr_util.json_encode(payload))
    fp.close()

    default_paths = DefaultPaths(
        "/var/log/scalyr-agent-2",
        "/etc/scalyr-agent-2/agent.json",
        "/var/lib/scalyr-agent-2",
    )

    config = Configuration(config_file, default_paths, None)
    config.parse()

    # we need to delete the config dir when done
    atexit.register(shutil.rmtree, config_dir)

    return config


DEFAULT_CONFIG = _create_configuration()

DEFAULT_CONTINUE_THROUGH = JsonObject({"start": "^--multi", "continueThrough": "^--"})
DEFAULT_CONTINUE_PAST = JsonObject({"start": r"\\$", "continuePast": r"\\$"})
DEFAULT_HALT_BEFORE = JsonObject({"start": "^--begin", "haltBefore": "^--end"})
DEFAULT_HALT_WITH = JsonObject({"start": "^--start", "haltWith": "^--stop"})
if __name__ == "__main__":
    unittest.main()
