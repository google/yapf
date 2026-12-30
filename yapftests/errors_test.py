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

import unittest
from unittest import mock

from yapf.pytree import pytree_utils
from yapf.yapflib import errors
from yapf.yapflib.yapf_api import FormatCode


class FormatErrorMsgTest(unittest.TestCase):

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


if __name__ == '__main__':
  unittest.main()
