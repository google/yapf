# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Tests for the yapf-diff command-line tool."""

import io
import sys
import unittest
from unittest import mock

from yapf_third_party.yapf_diff import yapf_diff


class YapfDiffTest(unittest.TestCase):

  def _RunDiff(self, diff, expected_ranges):
    argv = ['yapf-diff', '-i', '--style', 'pep8']
    with mock.patch.object(sys, 'argv', argv), mock.patch.object(
        sys, 'stdin',
        io.StringIO(diff)), mock.patch.object(yapf_diff.subprocess,
                                              'Popen') as popen:
      popen.return_value.communicate.return_value = ('', None)
      popen.return_value.returncode = 0
      yapf_diff.main()

    if expected_ranges:
      command = ['yapf', 'sample.py', '-i']
      for line_range in expected_ranges:
        command.extend(['--lines', line_range])
      command.extend(['--style', 'pep8'])
      popen.assert_called_once()
      self.assertEqual(popen.call_args[0][0], command)
    else:
      popen.assert_not_called()

  def testHunkContextWithPlusDigits(self):
    for default in ('+1', '"UTC+05:30"', '1'):
      with self.subTest(default=default):
        self._RunDiff(
            '--- a/sample.py\n'
            '+++ b/sample.py\n'
            '@@ -2 +2 @@ def compute(offset={}):\n'
            '-    return offset\n'
            '+    return offset+2\n'.format(default), ['2-2'])

  def testHunkContextWithLineCount(self):
    self._RunDiff(
        '--- a/sample.py\n'
        '+++ b/sample.py\n'
        '@@ -2,2 +2,2 @@ def compute(offset=+1):\n'
        '-    x = 1\n'
        '-    return x\n'
        '+    x=2\n'
        '+    return x+1\n', ['2-3'])

  def testDeletionOnlyHunkWithContext(self):
    self._RunDiff(
        '--- a/sample.py\n'
        '+++ b/sample.py\n'
        '@@ -2 +1,0 @@ def compute(offset = +1):\n'
        '-    x = 1\n', [])

  def testMultipleHunksWithExtraDelimiterInContext(self):
    self._RunDiff(
        '--- a/sample.py\n'
        '+++ b/sample.py\n'
        '@@ -2 +2 @@ def a(offset=+1):\n'
        '-    return offset\n'
        '+    return offset+2\n'
        '@@ -9 +8,0 @@ def b(offset=+1):\n'
        '-    x = 1\n'
        '@@ -13 +12,2 @@ def c(pair="+7,1 @@"):\n'
        '-    return pair\n'
        '+    value=pair\n'
        '+    return value\n', ['2-2', '12-13'])
