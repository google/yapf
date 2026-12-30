# Copyright 2026 The YAPF Authors. All Rights Reserved.
#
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
"""Tests for yapf.yapflib.errors."""

import os
import subprocess
import sys
import unittest
from unittest import mock

from yapf.pytree import pytree_utils
from yapf.yapflib import errors
from yapf.yapflib.yapf_api import FormatCode

from yapftests import yapf_test_helper


class FormatErrorMsgTest(yapf_test_helper.YAPFTest):

  def testParseErrorOfCodeThatPythonAccepts(self):
    # When Python accepts the code, the original ParseError is reported.
    with mock.patch.object(pytree_utils.ast, 'parse'):
      with self.assertRaisesRegex(errors.YapfError, r'^a\.py:2:4: bad input$'):
        FormatCode('x = 1\nx = = 2\n', filename='a.py')

  def testUnterminatedFString(self):
    with self.assertRaisesRegex(errors.YapfError, r'^a\.py:1:4: unterminated'):
      FormatCode("x = f'{y}\n", filename='a.py')

  def testTooDeeplyNestedInterpolation(self):
    with self.assertRaisesRegex(errors.YapfError, r'^a\.py: RecursionError: '):
      FormatCode("f'{" * 20000 + '\n', filename='a.py')

  def testTooDeeplyNestedBrackets(self):
    # This code is parsed, but formatting it exceeds the recursion limit.
    source = 'x = ' + '[' * 400 + ']' * 400 + '\n'
    process = subprocess.run([sys.executable, '-m', 'yapf'],
                             input=source.encode(),
                             stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE,
                             env=dict(
                                 os.environ,
                                 PYTHONPATH=os.pathsep.join(
                                     p for p in sys.path if p)))
    self.assertEqual(1, process.returncode)
    self.assertRegex(process.stderr, rb'^yapf: <stdin>: RecursionError: ')


if __name__ == '__main__':
  unittest.main()
